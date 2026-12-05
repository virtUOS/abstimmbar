# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Universität Osnabrück (virtUOS)

import io
import re
from typing import ClassVar
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone, translation
from PIL import Image, ImageDraw
from rest_framework import serializers

from common.i18n_fields import TranslatedMapMixin, resolve_translated_text
from live.models import MindmapContribution, MindmapNode, ParticipantToken, Run, Vote

from . import ai_generate, matrix, set_types
from .images import InvalidImageError, normalize_image
from .models import AnswerOption, Question, QuestionSet, Room, Section, UploadedImage
from .onboarding import seed_example_room
from .sanitize import clean_html

User = get_user_model()


class SanitizeTests(TestCase):
    def test_allows_editor_subset(self):
        html = "<p>Was ist <strong>richtig</strong>?</p><ul><li>A</li></ul>"
        self.assertEqual(clean_html(html), html)

    def test_strips_scripts_and_handlers(self):
        dirty = '<p onclick="x()">Hi<script>alert(1)</script></p>'
        self.assertEqual(clean_html(dirty), "<p>Hi</p>")

    def test_keeps_relative_media_images_only(self):
        self.assertIn("src", clean_html('<img src="/media/question-images/a.png">'))
        self.assertNotIn("src", clean_html('<img src="https://evil.example/x.png">'))
        self.assertNotIn("src", clean_html('<img src="data:image/png;base64,AAAA">'))


class RoomModelTests(TestCase):
    def test_room_gets_unique_word_code(self):
        room_a = Room.objects.create(title="Bio 101")
        room_b = Room.objects.create(title="Chemie")
        # Three lowercase ASCII words joined by hyphens, e.g. "tiger-komet-radio".
        parts = room_a.code.split("-")
        self.assertEqual(len(parts), 3)
        self.assertTrue(all(p.isascii() and p.isalpha() and p.islower() for p in parts))
        self.assertNotEqual(room_a.code, room_b.code)

    def test_code_survives_updates(self):
        room = Room.objects.create(title="Bio 101")
        code = room.code
        room.title = "Bio 102"
        room.save()
        self.assertEqual(room.code, code)


class QuestionModelTests(TestCase):
    def test_model_solution_and_participant_feedback_defaults(self):
        room = Room.objects.create(title="Bio 101")
        question_set = QuestionSet.objects.create(room=room, title="Set")
        question = Question.objects.create(
            question_set=question_set, kind="open_text", text="Q"
        )
        self.assertEqual(question.model_solution, "")
        self.assertFalse(question.participant_feedback)

    def test_serializer_round_trips_model_solution_and_participant_feedback(self):
        from rooms.serializers import QuestionSerializer

        room = Room.objects.create(title="Bio 101")
        question_set = QuestionSet.objects.create(room=room, title="Set")
        open_text_question = Question.objects.create(
            question_set=question_set,
            kind="open_text",
            text="Q",
            model_solution="Photosynthese wandelt Licht in Energie um.",
            participant_feedback=True,
        )
        data = QuestionSerializer(open_text_question).data
        self.assertIn("model_solution", data)
        self.assertIn("participant_feedback", data)
        self.assertEqual(
            data["model_solution"], "Photosynthese wandelt Licht in Energie um."
        )
        self.assertTrue(data["participant_feedback"])


class ApiTestCase(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="frank")
        self.other = User.objects.create_user(username="eve")
        # Outside a request, the active language is LANGUAGE_CODE ("en"), not
        # the content-canonical MODELTRANSLATION_DEFAULT_LANGUAGE ("de") —
        # override so this fixture's title lands in title_de like real
        # authored content would (#33 MR2; see ModeltranslationTests).
        with translation.override("de"):
            self.room = Room.objects.create(title="Bio 101")
        self.room.owners.add(self.owner)
        self.client.force_login(self.owner)


class RoomApiTests(ApiTestCase):
    def test_list_shows_only_own_rooms(self):
        foreign = Room.objects.create(title="Fremd")
        foreign.owners.add(self.other)
        payload = self.client.get("/api/rooms/").json()
        # title is a {"de","en"} map (#33 MR2); self.room's canonical (de)
        # value was set in ApiTestCase.setUp.
        titles = [room["title"] for room in payload["results"]]
        self.assertEqual(titles, [{"de": "Bio 101", "en": ""}])

    def test_list_reports_set_type_counts(self):
        # #75: the room card shows a per-type breakdown of its sets.
        QuestionSet.objects.create(room=self.room, title="L1", type="live_poll")
        QuestionSet.objects.create(room=self.room, title="L2", type="live_poll")
        QuestionSet.objects.create(room=self.room, title="Q1", type="self_paced")
        QuestionSet.objects.create(room=self.room, title="C1", type="self_check")
        QuestionSet.objects.create(room=self.room, title="C2", type="self_check")
        QuestionSet.objects.create(room=self.room, title="C3", type="self_check")
        room = next(
            r for r in self.client.get("/api/rooms/").json()["results"]
            if r["id"] == self.room.pk
        )
        self.assertEqual(
            room["set_type_counts"],
            {"live_poll": 2, "self_paced": 1, "self_check": 3, "meeting": 0},
        )
        self.assertEqual(room["question_set_count"], 6)

    def test_create_response_has_zeroed_set_type_counts(self):
        # The create response isn't annotated; the serializer falls back to a
        # grouped count, which is all zeros for a brand-new room.
        response = self.client.post(
            "/api/rooms/", {"title": "Leer"}, content_type="application/json"
        )
        self.assertEqual(
            response.json()["set_type_counts"],
            {"live_poll": 0, "self_paced": 0, "self_check": 0, "meeting": 0},
        )

    def test_create_room_assigns_owner_and_code(self):
        response = self.client.post(
            "/api/rooms/", {"title": "Neuer Raum"}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 201)
        room = Room.objects.get(pk=response.json()["id"])
        self.assertIn(self.owner, room.owners.all())
        self.assertEqual(response.json()["code"].count("-"), 2)  # three words

    def test_create_records_provenance(self):
        response = self.client.post(
            "/api/rooms/", {"title": "Mit Herkunft"}, content_type="application/json"
        )
        room = Room.objects.get(pk=response.json()["id"])
        self.assertEqual(room.created_by, self.owner)
        self.assertEqual(room.updated_by, self.owner)
        self.assertEqual(response.json()["created_by_name"], "frank")

    def test_update_records_editor(self):
        room = Room.objects.create(title="Alt", created_by=self.other)
        room.owners.add(self.owner)
        self.client.patch(
            f"/api/rooms/{room.pk}/", {"title": "Neu"}, content_type="application/json"
        )
        room.refresh_from_db()
        self.assertEqual(room.title, "Neu")
        self.assertEqual(room.updated_by, self.owner)  # editor, not creator
        self.assertEqual(room.created_by, self.other)  # unchanged

    def test_logo_in_presentation_flag(self):
        # Defaults to on; togglable per room.
        self.assertTrue(self.room.show_logo_in_presentation)
        response = self.client.patch(
            f"/api/rooms/{self.room.pk}/",
            {"show_logo_in_presentation": False},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.room.refresh_from_db()
        self.assertFalse(self.room.show_logo_in_presentation)

    def test_favorite_toggle(self):
        listing = self.client.get("/api/rooms/").json()["results"]
        self.assertFalse(listing[0]["is_favorite"])
        marked = self.client.post(f"/api/rooms/{self.room.pk}/favorite/").json()
        self.assertTrue(marked["is_favorite"])
        self.assertIn(self.owner, self.room.favorited_by.all())
        unmarked = self.client.delete(f"/api/rooms/{self.room.pk}/favorite/").json()
        self.assertFalse(unmarked["is_favorite"])

    def test_archive_toggle_and_listing(self):
        # Archiving removes the room from the overview and surfaces it in the
        # archive listing; unarchiving reverses both (#16).
        marked = self.client.post(f"/api/rooms/{self.room.pk}/archive/").json()
        self.assertTrue(marked["is_archived"])
        self.assertIn(self.owner, self.room.archived_by.all())
        overview = self.client.get("/api/rooms/").json()["results"]
        self.assertNotIn(self.room.pk, [r["id"] for r in overview])
        archived = self.client.get("/api/rooms/?archived=1").json()["results"]
        self.assertEqual([r["id"] for r in archived], [self.room.pk])
        unmarked = self.client.delete(f"/api/rooms/{self.room.pk}/archive/").json()
        self.assertFalse(unmarked["is_archived"])
        overview = self.client.get("/api/rooms/").json()["results"]
        self.assertIn(self.room.pk, [r["id"] for r in overview])

    def test_last_used_at_reflects_runs(self):
        from live.models import Run

        self.assertIsNone(self.client.get("/api/rooms/").json()["results"][0]["last_used_at"])
        qs = QuestionSet.objects.create(room=self.room, title="T")
        Run.objects.create(question_set=qs)
        payload = self.client.get("/api/rooms/").json()["results"][0]
        self.assertIsNotNone(payload["last_used_at"])

    def test_page_size_param(self):
        for i in range(3):
            r = Room.objects.create(title=f"R{i}")
            r.owners.add(self.owner)
        page = self.client.get("/api/rooms/?page_size=2").json()
        self.assertEqual(page["count"], 4)  # Bio 101 + 3
        self.assertEqual(len(page["results"]), 2)

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get("/api/rooms/").status_code, 403)

    def test_description_html_is_sanitized_on_write(self):
        # The editor now sends HTML (#49/#50); validate_description must run
        # it through the shared allowlist, stripping <script>.
        response = self.client.patch(
            f"/api/rooms/{self.room.pk}/",
            {"description": {"de": '<p>ok <strong>b</strong><script>x()</script></p>', "en": ""}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.room.refresh_from_db()
        self.assertEqual(self.room.description_de, "<p>ok <strong>b</strong></p>")

    def test_closing_info_html_link_gets_rel_noopener(self):
        response = self.client.patch(
            f"/api/rooms/{self.room.pk}/",
            {"closing_info": {"de": '<a href="https://x.io">l</a>', "en": ""}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.room.refresh_from_db()
        self.assertIn('rel="noopener"', self.room.closing_info_de)

    def test_room_is_lti_flag(self):
        from lti.models import LtiContextLink, LtiPlatform

        # a fresh non-LTI room the owner owns
        with translation.override("de"):
            plain = Room.objects.create(title="Plain")
        plain.owners.add(self.owner)
        # mark self.room as LTI-created
        platform = LtiPlatform.objects.create(
            name="P", issuer="https://lms.example", client_id="c1",
            auth_login_url="https://lms.example/auth",
            auth_token_url="https://lms.example/tok",
        )
        LtiContextLink.objects.create(platform=platform, context_id="ctx1", room=self.room)
        detail = self.client.get(f"/api/rooms/{self.room.id}/").json()
        self.assertTrue(detail["is_lti"])
        other = self.client.get(f"/api/rooms/{plain.id}/").json()
        self.assertFalse(other["is_lti"])


class QuestionSetApiTests(ApiTestCase):
    def test_create_and_counts(self):
        response = self.client.post(
            "/api/question-sets/",
            {"room": self.room.pk, "title": "Termin 1"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["reveal_answers"], "immediately")
        listing = self.client.get(f"/api/question-sets/?room={self.room.pk}").json()
        self.assertEqual(listing["results"][0]["question_count"], 0)
        self.assertFalse(listing["results"][0]["has_results"])

    def test_has_results_counts_mindmap_contributions(self):
        qs = QuestionSet.objects.create(room=self.room, title="Termin 1")
        question = Question.objects.create(question_set=qs, kind="mindmap", text="Q", position=0)
        run = Run.objects.create(question_set=qs)
        node = MindmapNode.objects.create(run=run, question=question, text="Wind", text_key="wind")
        token = ParticipantToken.objects.create(room=self.room)
        MindmapContribution.objects.create(node=node, token=token)
        listing = self.client.get(f"/api/question-sets/?room={self.room.pk}").json()
        self.assertTrue(listing["results"][0]["has_results"])
        detail = self.client.get(f"/api/question-sets/{qs.pk}/").json()
        self.assertTrue(detail["has_results"])

    def test_description_html_is_sanitized_on_write(self):
        # #49/#50: description is now authored HTML; validate_description
        # must sanitize it, dropping the foreign (non-/media/) image src.
        qs = QuestionSet.objects.create(room=self.room, title="Termin 1")
        response = self.client.patch(
            f"/api/question-sets/{qs.pk}/",
            {"description": {"de": '<p>x</p><img src="https://evil/a.png">', "en": ""}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        qs.refresh_from_db()
        self.assertNotIn("evil", qs.description_de)

    def test_cannot_create_in_foreign_room(self):
        foreign = Room.objects.create(title="Fremd")
        foreign.owners.add(self.other)
        response = self.client.post(
            "/api/question-sets/",
            {"room": foreign.pk, "title": "Einbruch"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_foreign_sets_are_invisible(self):
        foreign_room = Room.objects.create(title="Fremd")
        foreign_room.owners.add(self.other)
        foreign_set = QuestionSet.objects.create(room=foreign_room, title="Geheim")
        self.assertEqual(
            self.client.get(f"/api/question-sets/{foreign_set.pk}/").status_code, 404
        )

    def test_self_check_token_is_null_by_default_and_read_only(self):
        # #75 Phase 3: self_check_token is only ever set via the (not yet
        # built) publish action, never by a plain write.
        qs = QuestionSet.objects.create(room=self.room, title="Termin 1")
        response = self.client.get(f"/api/question-sets/{qs.pk}/")
        self.assertIsNone(response.json()["self_check_token"])

        response = self.client.patch(
            f"/api/question-sets/{qs.pk}/",
            {"self_check_token": "abc"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["self_check_token"])
        qs.refresh_from_db()
        self.assertIsNone(qs.self_check_token)


class QuestionApiTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.question_set = QuestionSet.objects.create(room=self.room, title="Termin 1")

    def _create_question(self, **overrides):
        payload = {
            "question_set": self.question_set.pk,
            "kind": "single_choice",
            "text": "<p>Was ist 2+2?</p>",
            "options": [
                {"text": "4", "is_correct": True},
                {"text": "5", "is_correct": False},
            ],
        }
        payload.update(overrides)
        return self.client.post(
            "/api/questions/", payload, content_type="application/json"
        )

    def test_wordcloud_grouping_capped_at_1000(self):
        ok = self._create_question(
            kind="word_cloud", options=[], wordcloud_grouping="x" * 1000
        )
        self.assertEqual(ok.status_code, 201)
        too_long = self._create_question(
            kind="word_cloud", options=[], wordcloud_grouping="x" * 1001
        )
        self.assertEqual(too_long.status_code, 400)
        self.assertIn("wordcloud_grouping", too_long.json())

    def test_create_with_nested_options(self):
        response = self._create_question()
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["position"], 0)
        # text is a {"de","en"} map (#33 MR2); a plain-string write (legacy
        # payload, as used by _create_question) lands in the canonical (de)
        # language only.
        self.assertEqual(
            [o["text"] for o in data["options"]],
            [{"de": "4", "en": ""}, {"de": "5", "en": ""}],
        )
        self.assertTrue(data["options"][0]["is_correct"])

    def test_binary_choice_round_trips(self):
        # The Ja/Nein preset persists a marker so the editor shows the
        # template quick-fill again on re-open (#79).
        response = self._create_question(
            binary_choice=True,
            options=[
                {"text": "Ja", "is_correct": True},
                {"text": "Nein", "is_correct": False},
            ],
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()["binary_choice"])
        qid = response.json()["id"]
        self.assertTrue(self.client.get(f"/api/questions/{qid}/").json()["binary_choice"])

    def test_binary_choice_defaults_false(self):
        self.assertFalse(self._create_question().json()["binary_choice"])

    def test_text_is_sanitized(self):
        response = self._create_question(text='<p>Hi<script>alert(1)</script></p>')
        # Sanitizing (validate_text) still runs per language inside the mixin.
        self.assertEqual(response.json()["text"], {"de": "<p>Hi</p>", "en": ""})

    def test_nested_update_replaces_options(self):
        question_id = self._create_question().json()["id"]
        keep_id = Question.objects.get(pk=question_id).options.first().pk
        response = self.client.put(
            f"/api/questions/{question_id}/",
            {
                "question_set": self.question_set.pk,
                "kind": "multiple_choice",
                "text": "<p>Neu</p>",
                "options": [
                    {"id": keep_id, "text": "vier", "is_correct": True},
                    {"text": "sechs", "is_correct": False},
                ],
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        options = list(AnswerOption.objects.filter(question_id=question_id))
        self.assertEqual(len(options), 2)
        self.assertEqual(options[0].pk, keep_id)
        self.assertEqual(options[0].text, "vier")

    def test_update_with_ids_preserves_options_and_their_votes(self):
        # Regression (#86): re-saving a question must UPDATE the existing option
        # rows (whose pks the votes point at), not delete+recreate them — else
        # every vote is orphaned. The Likert editor used to rebuild its scale
        # from scratch without ids; it now sends each row's id, exercised here.
        from live.models import ParticipantToken, Run, Vote

        question = Question.objects.create(
            question_set=self.question_set, kind=Question.Kind.LIKERT,
            text="<p>Gut?</p>",
        )
        steps = [
            AnswerOption.objects.create(question=question, text_de=t, position=i)
            for i, t in enumerate(["Stimme nicht zu", "", "", "", "Stimme zu"])
        ]
        run = Run.objects.create(question_set=self.question_set)
        for option in (steps[0], steps[3]):
            token = ParticipantToken.objects.create(room=self.room)
            Vote.objects.create(run=run, question=question, token=token).options.add(option)
        original_ids = [s.pk for s in steps]

        response = self.client.put(
            f"/api/questions/{question.pk}/",
            {
                "question_set": self.question_set.pk,
                "kind": "likert",
                "text": "<p>Immer noch gut?</p>",  # edit the question, then re-save
                "options": [
                    {"id": pk, "text": text, "is_correct": False}
                    for pk, text in zip(
                        original_ids,
                        ["Stimme gar nicht zu", "", "", "", "Stimme voll zu"],
                    )
                ],
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        # Same rows, same pks — so the votes still resolve.
        self.assertEqual(
            [o.pk for o in question.options.order_by("position")], original_ids
        )
        self.assertEqual(Vote.objects.filter(run=run, question=question).count(), 2)
        self.assertEqual(steps[0].votes.count(), 1)
        self.assertEqual(steps[3].votes.count(), 1)

    def test_word_cloud_rejects_options(self):
        response = self._create_question(kind="word_cloud")
        self.assertEqual(response.status_code, 400)

    def test_word_cloud_allow_multiple_derived_from_max(self):
        # #88: max==1 -> single (allow_multiple False, batch forced off);
        # max 0/5 -> multiple.
        r1 = self._create_question(
            kind="word_cloud", text="<p>A?</p>", options=[],
            wordcloud_max_answers=1, allow_multiple=True, wordcloud_batch_submit=True,
        )
        self.assertEqual(r1.status_code, 201)
        q1 = Question.objects.get(pk=r1.json()["id"])
        self.assertFalse(q1.allow_multiple)
        self.assertFalse(q1.wordcloud_batch_submit)
        for max_val in (0, 5):
            r = self._create_question(
                kind="word_cloud", text="<p>A?</p>", options=[],
                wordcloud_max_answers=max_val, allow_multiple=False,
            )
            self.assertEqual(r.status_code, 201)
            self.assertTrue(Question.objects.get(pk=r.json()["id"]).allow_multiple)

    def test_positions_append_and_reorder(self):
        first = self._create_question().json()["id"]
        second = self._create_question().json()["id"]
        self.assertEqual(Question.objects.get(pk=second).position, 1)
        response = self.client.post(
            f"/api/question-sets/{self.question_set.pk}/reorder/",
            {"question_ids": [second, first]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Question.objects.get(pk=second).position, 0)

    def test_reorder_rejects_incomplete_list(self):
        first = self._create_question().json()["id"]
        self._create_question()
        response = self.client.post(
            f"/api/question-sets/{self.question_set.pk}/reorder/",
            {"question_ids": [first]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_question_changes_touch_the_set(self):
        before = QuestionSet.objects.get(pk=self.question_set.pk).updated_at
        self._create_question()
        after = QuestionSet.objects.get(pk=self.question_set.pk).updated_at
        self.assertGreater(after, before)

    def _scaffold(self, **overrides):
        # Mimic "+ New question": create is exempt from content validation,
        # so this yields a saved question with empty text / blank options.
        payload = {
            "question_set": self.question_set.pk,
            "kind": "single_choice",
            "text": "",
            "options": [{"text": ""}, {"text": ""}],
        }
        payload.update(overrides)
        resp = self.client.post("/api/questions/", payload, content_type="application/json")
        self.assertEqual(resp.status_code, 201)  # create stays permissive
        return resp.json()["id"]

    def _patch(self, qid, **body):
        return self.client.patch(
            f"/api/questions/{qid}/", body, content_type="application/json"
        )

    def test_update_rejects_empty_text(self):
        qid = self._scaffold()
        resp = self._patch(qid, options=[{"text": "A"}, {"text": "B"}])
        self.assertEqual(resp.status_code, 400)
        self.assertIn("text", resp.json())

    def test_update_rejects_fewer_than_two_options(self):
        qid = self._scaffold()
        resp = self._patch(qid, text="<p>Q?</p>", options=[{"text": "only one"}])
        self.assertEqual(resp.status_code, 400)
        self.assertIn("options", resp.json())

    def test_update_rejects_blank_option_text(self):
        qid = self._scaffold()
        resp = self._patch(qid, text="<p>Q?</p>", options=[{"text": "A"}, {"text": "  "}])
        self.assertEqual(resp.status_code, 400)
        self.assertIn("options", resp.json())

    def test_update_accepts_valid_choice(self):
        qid = self._scaffold()
        resp = self._patch(qid, text="<p>Q?</p>", options=[{"text": "A"}, {"text": "B"}])
        self.assertEqual(resp.status_code, 200)

    def test_update_allows_image_only_option(self):
        qid = self._scaffold()
        resp = self._patch(
            qid,
            text="<p>Q?</p>",
            options=[{"text": "A"}, {"text": "", "image": "/media/uploads/x.webp"}],
        )
        self.assertEqual(resp.status_code, 200)

    def test_update_open_text_needs_text_not_options(self):
        qid = self._scaffold(kind="open_text", options=[])
        self.assertEqual(self._patch(qid, text="").status_code, 400)          # empty text
        self.assertEqual(self._patch(qid, text="<p>Prompt</p>").status_code, 200)

    def test_create_scaffold_still_allowed(self):
        # Guards the "+ New question" flow: empty create must NOT 400.
        self._scaffold()

    def test_update_rejects_clearing_canonical_via_map(self):
        qid = self._scaffold()
        # First give the question real canonical text, so the instance
        # fallback (used when the map's canonical key is absent) can't
        # accidentally mask a later explicit clear with old, valid text.
        setup = self._patch(
            qid,
            text="<p>Q?</p>",
            options=[{"text": "A"}, {"text": "B"}],
        )
        self.assertEqual(setup.status_code, 200)
        resp = self._patch(
            qid,
            text={"de": "", "en": "English only"},
            options=[{"text": "A"}, {"text": "B"}],
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("text", resp.json())

    def test_update_accepts_canonical_map_with_blank_secondary(self):
        qid = self._scaffold()
        resp = self._patch(
            qid,
            text={"de": "<p>Frage?</p>", "en": ""},
            options=[{"text": "A"}, {"text": "B"}],
        )
        self.assertEqual(resp.status_code, 200)


class TranslationStaleTests(ApiTestCase):
    """Stale question-text translation reporting (#91,
    basicbar_integrations.translation_sync / common.serializers.TranslationSyncMixin).
    """

    def setUp(self):
        super().setUp()
        self.question_set = QuestionSet.objects.create(room=self.room, title="Termin 1")

    def _create(self, **overrides):
        payload = {
            "question_set": self.question_set.pk,
            "kind": "open_text",
            "text": {"de": "<p>Frage?</p>", "en": "<p>Question?</p>"},
        }
        payload.update(overrides)
        return self.client.post(
            "/api/questions/", payload, content_type="application/json"
        )

    def test_synced_on_create_reports_no_stale(self):
        response = self._create(synced_fields=["text"])
        self.assertEqual(response.status_code, 201)
        qid = response.json()["id"]
        self.assertEqual(
            self.client.get(f"/api/questions/{qid}/").json()["translation_stale"], {}
        )

    def test_editing_one_language_marks_the_other_stale(self):
        qid = self._create(synced_fields=["text"]).json()["id"]
        # Accepting an AI rephrase of the German text only (the realistic
        # trigger, #91), leaving the still-correct-for-the-old-wording
        # English untouched.
        question = Question.objects.get(pk=qid)
        question.text_de = "<p>Neue Frage?</p>"
        question.save()
        data = self.client.get(f"/api/questions/{qid}/").json()
        self.assertEqual(data["translation_stale"], {"text": ["en"]})

    def test_synced_fields_re_baselines(self):
        qid = self._create(synced_fields=["text"]).json()["id"]
        question = Question.objects.get(pk=qid)
        question.text_de = "<p>Neue Frage?</p>"
        question.save()
        resp = self.client.patch(
            f"/api/questions/{qid}/",
            {"synced_fields": ["text"]},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = self.client.get(f"/api/questions/{qid}/").json()
        self.assertEqual(data["translation_stale"], {})

    def test_question_without_recorded_sync_is_never_stale(self):
        qid = self._create().json()["id"]  # no synced_fields -> no baseline
        data = self.client.get(f"/api/questions/{qid}/").json()
        self.assertEqual(data["translation_stale"], {})

    def test_synced_fields_is_write_only_and_ignores_unknown_names(self):
        response = self._create(synced_fields=["text"])
        self.assertNotIn("synced_fields", response.json())
        qid = response.json()["id"]
        self.assertNotIn(
            "synced_fields", self.client.get(f"/api/questions/{qid}/").json()
        )
        resp = self.client.patch(
            f"/api/questions/{qid}/",
            {"synced_fields": ["not_a_real_field"]},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.client.get(f"/api/questions/{qid}/").json()["translation_stale"], {}
        )


class BeforeAfterTests(ApiTestCase):
    """Vorher-Nachher-Fragen (#54)."""

    def setUp(self):
        super().setUp()
        self.question_set = QuestionSet.objects.create(room=self.room, title="Termin 1")

    def _create(self, **overrides):
        payload = {
            "question_set": self.question_set.pk,
            "kind": "single_choice",
            "text": "<p>Frage?</p>",
            "options": [
                {"text": "A", "is_correct": True},
                {"text": "B", "is_correct": False},
            ],
        }
        payload.update(overrides)
        return self.client.post(
            "/api/questions/", payload, content_type="application/json"
        ).json()

    def _add_after(self, question_id):
        return self.client.post(f"/api/questions/{question_id}/add-after/")

    def test_add_after_creates_linked_copy_at_end(self):
        before = self._create()
        # A second question so the after-question must land past it.
        self._create()
        response = self._add_after(before["id"])
        self.assertEqual(response.status_code, 201)
        after = response.json()
        self.assertEqual(after["before_question"], before["id"])
        self.assertTrue(after["is_after"])
        after_obj = Question.objects.get(pk=after["id"])
        self.assertEqual(after_obj.position, 2)  # appended at the end
        self.assertEqual(
            [o["text"] for o in after["options"]],
            [{"de": "A", "en": ""}, {"de": "B", "en": ""}],
        )
        # The before-question now reports its after-question.
        before_refetched = self.client.get(f"/api/questions/{before['id']}/").json()
        self.assertEqual(before_refetched["after_question"], after["id"])
        self.assertFalse(before_refetched["is_after"])

    def test_add_after_rejects_text_kind(self):
        wc = self._create(kind="word_cloud", options=[])
        self.assertEqual(self._add_after(wc["id"]).status_code, 400)

    def test_add_after_rejected_when_after_already_exists(self):
        before = self._create()
        self.assertEqual(self._add_after(before["id"]).status_code, 201)
        self.assertEqual(self._add_after(before["id"]).status_code, 400)

    def test_add_after_rejected_on_an_after_question(self):
        before = self._create()
        after_id = self._add_after(before["id"]).json()["id"]
        self.assertEqual(self._add_after(after_id).status_code, 400)

    def test_deleting_before_cascades_to_after(self):
        before = self._create()
        after_id = self._add_after(before["id"]).json()["id"]
        self.client.delete(f"/api/questions/{before['id']}/")
        self.assertFalse(Question.objects.filter(pk=after_id).exists())

    def test_deleting_after_keeps_before(self):
        before = self._create()
        after_id = self._add_after(before["id"]).json()["id"]
        self.client.delete(f"/api/questions/{after_id}/")
        self.assertTrue(Question.objects.filter(pk=before["id"]).exists())

    def test_editing_before_syncs_after_content_and_options(self):
        before = self._create()
        after_id = self._add_after(before["id"]).json()["id"]
        keep_id = Question.objects.get(pk=before["id"]).options.first().pk
        self.client.put(
            f"/api/questions/{before['id']}/",
            {
                "question_set": self.question_set.pk,
                "kind": "single_choice",
                "text": "<p>Neu?</p>",
                "options": [
                    {"id": keep_id, "text": "X", "is_correct": False},
                    {"text": "Y", "is_correct": True},
                    {"text": "Z", "is_correct": False},
                ],
            },
            content_type="application/json",
        )
        after = Question.objects.get(pk=after_id)
        self.assertEqual(after.text_de, "<p>Neu?</p>")
        self.assertEqual(
            [(o.text, o.is_correct) for o in after.options.all()],
            [("X", False), ("Y", True), ("Z", False)],
        )


class ImageUploadTests(ApiTestCase):
    def _png(self):
        buffer = io.BytesIO()
        Image.new("RGB", (4, 4), "green").save(buffer, format="PNG")
        buffer.seek(0)
        buffer.name = "test.png"
        return buffer

    def test_upload_returns_media_url(self):
        response = self.client.post("/api/images/", {"file": self._png()})
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()["url"].startswith("/media/question-images/"))

    def test_rejects_non_images(self):
        fake = io.BytesIO(b"not an image")
        fake.name = "evil.png"
        response = self.client.post("/api/images/", {"file": fake})
        self.assertEqual(response.status_code, 400)

    def test_requires_login(self):
        self.client.logout()
        response = self.client.post("/api/images/", {"file": self._png()})
        self.assertEqual(response.status_code, 403)

    def _big_photo(self):
        # sigma=80 (as in the Task-1 unit-test fixture) makes the noise PNG
        # ~7.6 MB, over the endpoint's own 5 MB gate before normalization
        # ever runs; sigma=20 keeps it a genuinely large, incompressible
        # 2000x1500 photo (well above the 1600px downscale threshold) while
        # staying safely under 5 MB (~4.3 MB, consistently across runs).
        buffer = io.BytesIO()
        Image.effect_noise((2000, 1500), 20).convert("RGB").save(
            buffer, format="PNG", optimize=True
        )
        buffer.seek(0)
        buffer.name = "photo.png"
        return buffer

    def test_upload_stores_webp_and_downscales(self):
        response = self.client.post("/api/images/", {"file": self._big_photo()})
        self.assertEqual(response.status_code, 201)
        url = response.json()["url"]
        self.assertTrue(url.startswith("/media/question-images/"))
        self.assertTrue(url.endswith(".webp"))
        stored = UploadedImage.objects.latest("id")
        with Image.open(stored.file.path) as out:
            self.assertEqual(out.format, "WEBP")
            self.assertEqual(max(out.size), 1600)

    def test_animated_gif_kept_as_gif(self):
        colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255)]
        frames = [Image.new("RGB", (80, 80), color) for color in colors]
        buffer = io.BytesIO()
        frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:])
        buffer.seek(0)
        buffer.name = "anim.gif"
        response = self.client.post("/api/images/", {"file": buffer})
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()["url"].endswith(".gif"))

    def test_rejects_oversize_before_processing(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        big = SimpleUploadedFile(
            "big.png", b"\0" * (20 * 1024 * 1024 + 1), content_type="image/png"
        )
        response = self.client.post("/api/images/", {"file": big})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "The image is larger than 20 MB.")

    def test_accepts_photo_over_five_mb_and_shrinks_it(self):
        # #280: phone photos above the old 5 MB gate must be accepted; the
        # stored WebP is downscaled and far smaller than the upload.
        buffer = io.BytesIO()
        Image.effect_noise((2000, 1500), 80).convert("RGB").save(buffer, format="PNG")
        size = buffer.tell()
        self.assertGreater(size, 5 * 1024 * 1024)
        buffer.seek(0)
        buffer.name = "phone.png"
        response = self.client.post("/api/images/", {"file": buffer})
        self.assertEqual(response.status_code, 201)
        stored = UploadedImage.objects.latest("id")
        self.assertLess(stored.file.size, size)
        with Image.open(stored.file.path) as out:
            self.assertEqual(max(out.size), 1600)

    def test_rejects_large_animated_image(self):
        # Animated images are stored untranscoded, so the tighter limit stays.
        frames = [Image.new("RGB", (80, 80), color) for color in ("red", "blue")]
        buffer = io.BytesIO()
        frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:])
        buffer.seek(0)
        buffer.name = "anim.gif"
        with patch("rooms.views.MAX_ANIMATED_IMAGE_BYTES", 10):
            response = self.client.post("/api/images/", {"file": buffer})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(UploadedImage.objects.exists())


class TransferTests(ApiTestCase):
    """Duplicate/export/import (transfer.py), map-aware (#33 MR2 Task 6).

    Fixtures set the ``_de``/``_en`` columns explicitly rather than the bare
    accessor — the active language while these are created (no request in
    progress) is settings.LANGUAGE_CODE ("en"), not the content-canonical
    "de", so a bare-accessor write would land the fixture's content in the
    wrong column for a meaningful bilingual round-trip test.
    """

    def setUp(self):
        super().setUp()
        self.question_set = QuestionSet.objects.create(
            room=self.room, title_de="Termin 1", title_en="Session 1",
        )
        question = Question.objects.create(
            question_set=self.question_set,
            kind="single_choice",
            text_de="<p>2+2?</p>", text_en="<p>What is 2+2?</p>",
            shuffle_options=True,
        )
        AnswerOption.objects.create(
            question=question, text_de="4", text_en="four", is_correct=True
        )
        AnswerOption.objects.create(
            question=question, text_de="5", text_en="five", position=1
        )
        Question.objects.create(
            question_set=self.question_set, kind="word_cloud",
            text_de="<p>Wort?</p>", text_en="<p>Word?</p>", position=1,
        )

    def test_duplicate_into_same_room(self):
        # Reproduce an English-UI author (active language "en") duplicating
        # a set: the "duplicate" API action must build the "(Kopie)" suffix
        # from the CANONICAL (title_de) column, never the bare accessor
        # (which follows the active UI language) — otherwise the English
        # active-language text would leak into title_de and the correct
        # German canonical title would be lost.
        with translation.override("en"):
            response = self.client.post(
                f"/api/question-sets/{self.question_set.pk}/duplicate/",
                {},
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 201)
        clone = QuestionSet.objects.get(pk=response.json()["id"])
        self.assertEqual(clone.title_de, "Termin 1 (Kopie)")
        self.assertEqual(clone.title_en, "Session 1")
        self.assertEqual(clone.room, self.room)
        self.assertEqual(clone.questions.count(), 2)
        self.assertEqual(clone.questions.first().options.count(), 2)

    def test_duplicate_copies_all_language_columns(self):
        """duplicate_set() itself — not the view's single-string title
        override — copies every translatable field's both language columns
        verbatim (#33 MR2 Task 6)."""
        from .transfer import duplicate_set

        target = Room.objects.create(title="Anderer Raum")
        target.owners.add(self.owner)
        clone = duplicate_set(self.question_set, target)
        self.assertEqual(clone.title_de, "Termin 1")
        self.assertEqual(clone.title_en, "Session 1")
        question = clone.questions.get(kind="single_choice")
        self.assertEqual(question.text_de, "<p>2+2?</p>")
        self.assertEqual(question.text_en, "<p>What is 2+2?</p>")
        option = question.options.get(text_de="4")
        self.assertEqual(option.text_en, "four")

    def test_duplicate_same_room_suffixes_canonical_title_only(self):
        # Uniqueness dedupes on the canonical column (Task 6 fix); the
        # non-canonical title is copied as-is, never suffixed.
        from .transfer import duplicate_set

        clone = duplicate_set(self.question_set, self.room)
        self.assertEqual(clone.title_de, "Termin 1 (2)")
        self.assertEqual(clone.title_en, "Session 1")

    def test_duplicate_copies_reveal_override(self):
        # #28: the per-question reveal override survives duplication.
        q = self.question_set.questions.first()
        q.reveal_answers = "immediately"
        q.save(update_fields=["reveal_answers"])
        response = self.client.post(
            f"/api/question-sets/{self.question_set.pk}/duplicate/",
            {},
            content_type="application/json",
        )
        clone = QuestionSet.objects.get(pk=response.json()["id"])
        self.assertEqual(
            clone.questions.first().reveal_answers, "immediately"
        )

    def test_duplicate_into_other_own_room(self):
        target = Room.objects.create(title="Neues Semester")
        target.owners.add(self.owner)
        response = self.client.post(
            f"/api/question-sets/{self.question_set.pk}/duplicate/",
            {"room": target.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(QuestionSet.objects.filter(room=target).count(), 1)
        # Original bleibt unverändert.
        self.assertEqual(self.question_set.questions.count(), 2)

    def test_duplicate_into_foreign_room_rejected(self):
        foreign = Room.objects.create(title="Fremd")
        foreign.owners.add(self.other)
        response = self.client.post(
            f"/api/question-sets/{self.question_set.pk}/duplicate/",
            {"room": foreign.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_export_import_roundtrip(self):
        """v2 export→import round-trip: both languages of every
        translatable field survive (#33 MR2 Task 6)."""
        export = self.client.get(
            f"/api/question-sets/{self.question_set.pk}/export/"
        )
        self.assertEqual(export.status_code, 200)
        self.assertIn("attachment", export["Content-Disposition"])
        data = export.json()
        self.assertEqual(data["format"], "abstimmbar-set-v3")
        self.assertEqual(data["images"], {})
        self.assertEqual(data["title"], {"de": "Termin 1", "en": "Session 1"})

        target = Room.objects.create(title="Anderer Raum")
        target.owners.add(self.owner)
        response = self.client.post(
            f"/api/rooms/{target.pk}/import-set/", data, content_type="application/json"
        )
        self.assertEqual(response.status_code, 201)
        imported = QuestionSet.objects.get(pk=response.json()["id"])
        self.assertEqual(imported.title_de, "Termin 1")
        self.assertEqual(imported.title_en, "Session 1")
        self.assertEqual(imported.questions.count(), 2)
        first = imported.questions.get(kind="single_choice")
        self.assertEqual(first.text_de, "<p>2+2?</p>")
        self.assertEqual(first.text_en, "<p>What is 2+2?</p>")
        self.assertTrue(first.shuffle_options)
        option = first.options.get(text_de="4")
        self.assertTrue(option.is_correct)
        self.assertEqual(option.text_en, "four")

    def test_ordering_option_order_survives_export_import(self):
        """An `ordering` question has no separate "correct order" column —
        the authored solution is AnswerOption.position itself (#72 T1). This
        must survive export -> import unchanged: same option texts at the
        same positions, in a fresh room (#72 T10)."""
        from .transfer import export_set, import_set

        oq = Question.objects.create(
            question_set=self.question_set, kind=Question.Kind.ORDERING,
            text_de="<p>Reihenfolge?</p>", text_en="<p>Order?</p>", position=2,
        )
        AnswerOption.objects.create(
            question=oq, text_de="Erst", text_en="First", position=0
        )
        AnswerOption.objects.create(
            question=oq, text_de="Zweitens", text_en="Second", position=1
        )
        AnswerOption.objects.create(
            question=oq, text_de="Drittens", text_en="Third", position=2
        )

        data = export_set(self.question_set)
        exported = next(q for q in data["questions"] if q["kind"] == "ordering")
        self.assertEqual(
            [o["text"]["de"] for o in exported["options"]],
            ["Erst", "Zweitens", "Drittens"],
        )

        target = Room.objects.create(title="Anderer Raum")
        target.owners.add(self.owner)
        imported = import_set(target, data)
        imported_q = imported.questions.get(kind="ordering")
        self.assertEqual(imported_q.kind, "ordering")
        self.assertEqual(
            list(
                imported_q.options.order_by("position").values_list(
                    "text_de", flat=True
                )
            ),
            ["Erst", "Zweitens", "Drittens"],
        )

    def test_import_sanitizes_and_validates(self):
        """A v1 (legacy plain-string) import file lands every translatable
        value in the canonical (de) column only; en stays empty (#33 MR2
        Task 6)."""
        payload = {
            "format": "abstimmbar-set-v1",
            "title": "Böse",
            "questions": [
                {
                    "kind": "single_choice",
                    "text": '<p>Hi<script>alert(1)</script></p>',
                    "options": [{"text": "a", "is_correct": False}],
                }
            ],
        }
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 201)
        question_set = QuestionSet.objects.get(pk=response.json()["id"])
        self.assertEqual(question_set.title_de, "Böse")
        self.assertIsNone(question_set.title_en)
        question = question_set.questions.get()
        self.assertEqual(question.text_de, "<p>Hi</p>")
        self.assertIsNone(question.text_en)
        option = question.options.get()
        self.assertEqual(option.text_de, "a")
        self.assertIsNone(option.text_en)

        bad = {"format": "somethingelse"}
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", bad, content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)

    def test_import_accepts_body_above_django_default_limit(self):
        """DRF 3.17+ applies DATA_UPLOAD_MAX_MEMORY_SIZE to JSON request.data;
        a ~3 MB export must still import (default limit is 2.5 MB)."""
        payload = {
            "format": "abstimmbar-set-v1",
            "title": "Gross",
            "description": "x" * 3_000_000,
            "questions": [
                {
                    "kind": "single_choice",
                    "text": "<p>Hi</p>",
                    "options": [{"text": "a", "is_correct": False}],
                }
            ],
        }
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 201, response.content[:300])

    def test_import_rejects_body_above_upload_limit_cleanly(self):
        """A body over DATA_UPLOAD_MAX_MEMORY_SIZE is a clean 400 (Django's
        SuspiciousOperation handler, HTML body), not a 500."""
        from django.conf import settings

        payload = {
            "format": "abstimmbar-set-v1",
            "title": "Riesig",
            "description": "x" * (settings.DATA_UPLOAD_MAX_MEMORY_SIZE + 1024),
            "questions": [],
        }
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)

    def test_import_as_file_upload_above_json_body_limit(self):
        """#290: exports with embedded images come as a multipart file, which
        may exceed DATA_UPLOAD_MAX_MEMORY_SIZE (only this endpoint)."""
        import json as _json

        from django.conf import settings
        from django.core.files.uploadedfile import SimpleUploadedFile

        payload = {
            "format": "abstimmbar-set-v1",
            "title": "Gross",
            "description": "x" * (settings.DATA_UPLOAD_MAX_MEMORY_SIZE + 1024),
            "questions": [],
        }
        upload = SimpleUploadedFile(
            "set.json", _json.dumps(payload).encode(), content_type="application/json"
        )
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", {"file": upload}
        )
        self.assertEqual(response.status_code, 201, response.content[:300])

    def test_import_file_over_cap_or_not_json_is_400(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        url = f"/api/rooms/{self.room.pk}/import-set/"
        with self.settings(SET_IMPORT_MAX_BYTES=100):
            big = SimpleUploadedFile("set.json", b"{" + b" " * 200 + b"}")
            self.assertEqual(self.client.post(url, {"file": big}).status_code, 400)
        junk = SimpleUploadedFile("set.json", b"\xff\xfe not json")
        self.assertEqual(self.client.post(url, {"file": junk}).status_code, 400)

    def test_import_v2_sanitizes_non_canonical_language(self):
        """A v2 file's per-language map is sanitized in EVERY language, not
        just the canonical one — a <script> hidden in the "en" entry must
        not survive import."""
        payload = {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Hi", "en": "Hi"},
            "questions": [
                {
                    "kind": "single_choice",
                    "text": {
                        "de": "<p>Hi</p>",
                        "en": "<p>x<script>alert(1)</script></p>",
                    },
                    "options": [{"text": {"de": "a", "en": "a"}, "is_correct": False}],
                }
            ],
        }
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 201)
        question_set = QuestionSet.objects.get(pk=response.json()["id"])
        question = question_set.questions.get()
        self.assertEqual(question.text_de, "<p>Hi</p>")
        self.assertNotIn("<script", question.text_en)
        self.assertEqual(question.text_en, "<p>x</p>")

    def test_import_sanitizes_set_description(self):
        """The set-level ``description`` is sanitized per language on import
        too, not just question ``text`` (#49) — a <script> tag is stripped
        and an external <img> src is dropped, in every language."""
        payload = {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Hi", "en": "Hi"},
            "description": {
                "de": (
                    '<p>Hallo<script>alert(1)</script>'
                    '<img src="https://evil.example/x.png"></p>'
                ),
                "en": (
                    '<p>Hi<script>alert(2)</script>'
                    '<img src="https://evil.example/y.png"></p>'
                ),
            },
            "questions": [
                {
                    "kind": "single_choice",
                    "text": {"de": "<p>Hi</p>", "en": "<p>Hi</p>"},
                    "options": [{"text": {"de": "a", "en": "a"}, "is_correct": False}],
                }
            ],
        }
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 201)
        question_set = QuestionSet.objects.get(pk=response.json()["id"])
        self.assertNotIn("<script", question_set.description_de)
        self.assertNotIn("evil.example", question_set.description_de)
        self.assertEqual(question_set.description_de, "<p>Hallo<img></p>")
        self.assertNotIn("<script", question_set.description_en)
        self.assertNotIn("evil.example", question_set.description_en)
        self.assertEqual(question_set.description_en, "<p>Hi<img></p>")

    def test_import_v2_blank_non_canonical_language(self):
        """A v2 file may explicitly leave a non-canonical language blank;
        the column ends up empty, not the placeholder string "None" or
        similar."""
        payload = {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Hi", "en": ""},
            "questions": [
                {
                    "kind": "single_choice",
                    "text": {"de": "<p>Hi</p>", "en": ""},
                    "options": [{"text": {"de": "a", "en": ""}, "is_correct": False}],
                }
            ],
        }
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 201)
        question_set = QuestionSet.objects.get(pk=response.json()["id"])
        self.assertEqual(question_set.title_de, "Hi")
        self.assertFalse(question_set.title_en)
        question = question_set.questions.get()
        self.assertFalse(question.text_en)

    def test_import_requires_room_owner(self):
        foreign = Room.objects.create(title="Fremd")
        foreign.owners.add(self.other)
        response = self.client.post(
            f"/api/rooms/{foreign.pk}/import-set/",
            {"format": "abstimmbar-set-v1", "title": "x", "questions": []},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)

    def test_duplicate_preserves_set_type(self):
        """#75 final review: duplicate_set() must carry the set's ``type``
        onto the clone — before this fix it silently fell back to the
        model's default (live_poll), turning a duplicated Quiz-Block into a
        Live poll."""
        from .transfer import duplicate_set

        self.question_set.type = QuestionSet.SetType.SELF_PACED
        self.question_set.save(update_fields=["type"])
        clone = duplicate_set(self.question_set, self.room)
        self.assertEqual(clone.type, QuestionSet.SetType.SELF_PACED)

    def test_export_import_roundtrip_preserves_set_type(self):
        """export_set() includes ``type``, and import_set() applies it —
        a self_paced set survives an export/import round-trip as
        self_paced, not the default live_poll."""
        from .transfer import export_set, import_set

        self.question_set.type = QuestionSet.SetType.SELF_PACED
        self.question_set.save(update_fields=["type"])
        data = export_set(self.question_set)
        self.assertEqual(data["type"], QuestionSet.SetType.SELF_PACED)

        target = Room.objects.create(title="Anderer Raum")
        target.owners.add(self.owner)
        imported = import_set(target, data)
        self.assertEqual(imported.type, QuestionSet.SetType.SELF_PACED)

    def test_import_defaults_type_when_missing_or_invalid(self):
        """A foreign/legacy file without a ``type`` key, or with an invalid
        one, imports as live_poll rather than erroring out."""
        from .transfer import import_set

        base_payload = {
            "format": "abstimmbar-set-v1",
            "title": "x",
            "questions": [],
        }
        imported = import_set(self.room, dict(base_payload))
        self.assertEqual(imported.type, QuestionSet.SetType.LIVE_POLL)

        imported_invalid = import_set(
            self.room, {**base_payload, "title": "y", "type": "not-a-type"}
        )
        self.assertEqual(imported_invalid.type, QuestionSet.SetType.LIVE_POLL)

    def test_import_drops_traversal_option_images(self):
        """Option images from a foreign file keep only genuine /media/ paths;
        encoded dot segments, control characters, query strings and
        over-long URLs are dropped (basicbar-integrations 0.2.1)."""
        from .transfer import import_set

        images = [
            "/media/questions/ok.png",
            "/media/%2e%2e/%2e%2e/etc/passwd",
            "/media/a%252e%252e/x.png",
            "/media/a\t/../../secret.png",
            "/media/x.png?..",
            "/media/" + "a" * 300 + ".png",
        ]
        imported = import_set(self.room, {
            "format": "abstimmbar-set-v1",
            "title": "images",
            "questions": [{
                "kind": "single_choice",
                "text": "<p>Q</p>",
                "options": [{"text": str(i), "image": url} for i, url in enumerate(images)],
            }],
        })
        stored = list(
            AnswerOption.objects.filter(question__question_set=imported)
            .order_by("position").values_list("image", flat=True)
        )
        self.assertEqual(stored, ["/media/questions/ok.png", "", "", "", "", ""])

    def test_duplicate_preserves_quiz_time_limit(self):
        """#75 final review: duplicate_set() must carry ``quiz_time_limit``
        onto the clone, like it already does for ``type``."""
        from .transfer import duplicate_set

        self.question_set.type = QuestionSet.SetType.SELF_PACED
        self.question_set.quiz_time_limit = 300
        self.question_set.save(update_fields=["type", "quiz_time_limit"])
        clone = duplicate_set(self.question_set, self.room)
        self.assertEqual(clone.quiz_time_limit, 300)

    def test_export_import_roundtrip_preserves_quiz_time_limit(self):
        """export_set() includes ``quiz_time_limit``, and import_set()
        applies it for a self_paced set."""
        from .transfer import export_set, import_set

        self.question_set.type = QuestionSet.SetType.SELF_PACED
        self.question_set.quiz_time_limit = 300
        self.question_set.save(update_fields=["type", "quiz_time_limit"])
        data = export_set(self.question_set)
        self.assertEqual(data["quiz_time_limit"], 300)

        target = Room.objects.create(title="Anderer Raum")
        target.owners.add(self.owner)
        imported = import_set(target, data)
        self.assertEqual(imported.quiz_time_limit, 300)

    def test_export_import_roundtrip_preserves_model_solution_and_feedback(self):
        """A free-text question's model solution and participant-feedback
        switch survive export/import (they were silently dropped before)."""
        from .transfer import export_set, import_set

        Question.objects.create(
            question_set=self.question_set,
            kind=Question.Kind.OPEN_TEXT,
            text_de="Was zeichnet eine anonyme Umfrage aus?",
            model_solution="Keine Rückschlüsse auf die antwortende Person.",
            participant_feedback=True,
            ai_evaluate=True,
            position=99,
        )
        data = export_set(self.question_set)
        item = next(q for q in data["questions"] if q["kind"] == Question.Kind.OPEN_TEXT)
        self.assertEqual(item["model_solution"], "Keine Rückschlüsse auf die antwortende Person.")
        self.assertTrue(item["participant_feedback"])

        target = Room.objects.create(title="Anderer Raum")
        target.owners.add(self.owner)
        imported = import_set(target, data)
        q = imported.questions.get(kind=Question.Kind.OPEN_TEXT)
        self.assertEqual(q.model_solution, "Keine Rückschlüsse auf die antwortende Person.")
        self.assertTrue(q.participant_feedback)

    def test_import_without_model_solution_keys_uses_defaults(self):
        """Older export files lack the keys → empty solution, feedback off."""
        from .transfer import import_set

        imported = import_set(
            self.room,
            {
                "format": "abstimmbar-set-v1",
                "title": "x",
                "questions": [{"kind": "open_text", "text": {"de": "Frage"}, "options": []}],
            },
        )
        q = imported.questions.get()
        self.assertEqual(q.model_solution, "")
        self.assertFalse(q.participant_feedback)

    def test_import_rejects_invalid_quiz_time_limit(self):
        """A foreign/legacy file with an implausible ``quiz_time_limit``
        (negative, non-int, or out of range) imports as None rather than
        erroring out or storing garbage."""
        from .transfer import import_set

        base_payload = {
            "format": "abstimmbar-set-v1",
            "title": "x",
            "type": QuestionSet.SetType.SELF_PACED,
            "questions": [],
        }
        for bad in (-1, "x", 0, 24 * 3600 + 1):
            imported = import_set(self.room, {**base_payload, "quiz_time_limit": bad})
            self.assertIsNone(imported.quiz_time_limit)

    def test_import_ignores_quiz_time_limit_for_non_self_paced_type(self):
        """A ``quiz_time_limit`` carried on a non-self_paced payload (e.g. a
        hand-edited or legacy file) is dropped — the field is only
        meaningful for self_paced sets."""
        from .transfer import import_set

        imported = import_set(
            self.room,
            {
                "format": "abstimmbar-set-v1",
                "title": "x",
                "type": QuestionSet.SetType.LIVE_POLL,
                "quiz_time_limit": 300,
                "questions": [],
            },
        )
        self.assertIsNone(imported.quiz_time_limit)

    def test_duplicate_preserves_present_results_after(self):
        # #75: duplicate_set() must carry present_results_after onto the
        # clone, including a non-default (False) value.
        from .transfer import duplicate_set

        self.question_set.present_results_after = False
        self.question_set.save(update_fields=["present_results_after"])
        clone = duplicate_set(self.question_set, self.room)
        self.assertFalse(clone.present_results_after)

    def test_export_import_roundtrip_preserves_present_results_after(self):
        """export_set() includes ``present_results_after``, and
        import_set() applies a False value rather than silently reverting
        to the field's True default."""
        from .transfer import export_set, import_set

        self.question_set.present_results_after = False
        self.question_set.save(update_fields=["present_results_after"])
        data = export_set(self.question_set)
        self.assertFalse(data["present_results_after"])

        target = Room.objects.create(title="Anderer Raum")
        target.owners.add(self.owner)
        imported = import_set(target, data)
        self.assertFalse(imported.present_results_after)

    def test_import_defaults_present_results_after_when_missing(self):
        """A foreign/legacy file without ``present_results_after`` imports
        as True (the field's default), not False."""
        from .transfer import import_set

        imported = import_set(
            self.room,
            {
                "format": "abstimmbar-set-v1",
                "title": "y",
                "type": QuestionSet.SetType.SELF_PACED,
                "questions": [],
            },
        )
        self.assertTrue(imported.present_results_after)

    def test_duplicate_preserves_allow_back_navigation_and_shuffle_questions(self):
        # #75 (Quiz-Block Phase 2): duplicate_set() must carry both new
        # fields onto the clone, including non-default values.
        from .transfer import duplicate_set

        self.question_set.allow_back_navigation = False
        self.question_set.shuffle_questions = True
        self.question_set.save(update_fields=["allow_back_navigation", "shuffle_questions"])
        clone = duplicate_set(self.question_set, self.room)
        self.assertFalse(clone.allow_back_navigation)
        self.assertTrue(clone.shuffle_questions)

    def test_export_import_roundtrip_preserves_allow_back_navigation_and_shuffle_questions(self):
        """export_set() includes both fields, and import_set() applies
        non-default values rather than silently reverting to the field
        defaults."""
        from .transfer import export_set, import_set

        self.question_set.allow_back_navigation = False
        self.question_set.shuffle_questions = True
        self.question_set.save(update_fields=["allow_back_navigation", "shuffle_questions"])
        data = export_set(self.question_set)
        self.assertFalse(data["allow_back_navigation"])
        self.assertTrue(data["shuffle_questions"])

        target = Room.objects.create(title="Anderer Raum")
        target.owners.add(self.owner)
        imported = import_set(target, data)
        self.assertFalse(imported.allow_back_navigation)
        self.assertTrue(imported.shuffle_questions)

    def test_import_defaults_allow_back_navigation_and_shuffle_questions_when_missing(self):
        """A foreign/legacy file without these keys imports with the
        field defaults (True / False), not their opposite."""
        from .transfer import import_set

        imported = import_set(
            self.room,
            {
                "format": "abstimmbar-set-v1",
                "title": "z",
                "type": QuestionSet.SetType.SELF_PACED,
                "questions": [],
            },
        )
        self.assertTrue(imported.allow_back_navigation)
        self.assertFalse(imported.shuffle_questions)


class DuplicateQuestionTests(ApiTestCase):
    """QuestionViewSet.duplicate (#359): copy a question in place, directly
    after the original, without results or after-question link."""

    def setUp(self):
        super().setUp()
        self.set = QuestionSet.objects.create(room=self.room, title="Set")
        self.a = Question.objects.create(
            question_set=self.set, kind="open_text", text="A", position=0,
        )
        self.b = Question.objects.create(
            question_set=self.set, kind="single_choice", text="B", position=1,
        )
        self.c = Question.objects.create(
            question_set=self.set, kind="open_text", text="C", position=2,
        )

    def dup(self, question):
        return self.client.post(f"/api/questions/{question.pk}/duplicate/")

    def order(self):
        return [q.pk for q in self.set.questions.all()]

    def test_duplicate_inserts_right_after_original(self):
        response = self.dup(self.b)
        self.assertEqual(response.status_code, 201)
        copy = Question.objects.get(pk=response.json()["id"])
        self.assertEqual(self.order(), [self.a.pk, self.b.pk, copy.pk, self.c.pk])
        self.assertEqual(copy.position, self.b.position + 1)
        self.c.refresh_from_db()
        self.assertEqual(self.c.position, 3)
        self.assertEqual(response.json()["question_set"], self.set.pk)

    def test_duplicate_keeps_section_options_and_translations(self):
        section = Section.objects.create(question_set=self.set, title="S")
        self.b.section = section
        self.b.text_de = "Text de"
        self.b.text_en = "Text en"
        self.b.save()
        for i, (de, en, ok) in enumerate(
            [("a", "A", True), ("b", "B", False), ("c", "C", False)]
        ):
            AnswerOption.objects.create(
                question=self.b, text_de=de, text_en=en, is_correct=ok, position=i,
            )
        response = self.dup(self.b)
        copy = Question.objects.get(pk=response.json()["id"])
        self.assertEqual(copy.section_id, section.pk)
        self.assertEqual(copy.text_de, "Text de")
        self.assertEqual(copy.text_en, "Text en")
        self.assertEqual(copy.kind, self.b.kind)
        self.assertEqual(
            list(copy.options.order_by("position").values_list("text_de", "text_en", "is_correct")),
            [("a", "A", True), ("b", "B", False), ("c", "C", False)],
        )
        self.assertEqual(self.b.options.count(), 3)

    def test_duplicate_has_no_votes_and_original_results_untouched(self):
        from live.models import ParticipantToken, Run, Vote

        run = Run.objects.create(question_set=self.set)
        token = ParticipantToken.objects.create(room=self.room)
        Vote.objects.create(run=run, question=self.b, token=token, text="x")
        response = self.dup(self.b)
        copy = Question.objects.get(pk=response.json()["id"])
        self.assertFalse(copy.votes.exists())
        self.assertEqual(self.b.votes.count(), 1)

    def test_duplicate_of_after_question_is_standalone(self):
        after = Question.objects.create(
            question_set=self.set, kind="single_choice", text="After",
            position=3, before_question=self.b,
        )
        response = self.dup(after)
        self.assertEqual(response.status_code, 201)
        copy = Question.objects.get(pk=response.json()["id"])
        self.assertIsNone(copy.before_question)
        after.refresh_from_db()
        self.assertEqual(after.before_question_id, self.b.pk)

    def test_duplicate_with_equal_positions(self):
        # Legacy data: two questions share a position (ordering: position, id).
        self.c.position = self.b.position
        self.c.save()
        for original in (self.b, self.c):
            before = self.order()
            response = self.dup(original)
            copy_id = response.json()["id"]
            expected = list(before)
            expected.insert(expected.index(original.pk) + 1, copy_id)
            self.assertEqual(self.order(), expected)

    def test_duplicate_foreign_question_404(self):
        self.client.force_login(self.other)
        count = Question.objects.count()
        self.assertEqual(self.dup(self.b).status_code, 404)
        self.assertEqual(Question.objects.count(), count)


class CopyQuestionsTests(ApiTestCase):
    """QuestionSetViewSet.copy_questions (#87): deep-copy questions from any
    of the user's sets into a target set, no results, appended in order."""

    def setUp(self):
        super().setUp()
        self.source = QuestionSet.objects.create(room=self.room, title="Quelle")
        self.q1 = Question.objects.create(
            question_set=self.source, kind="single_choice", text="Frage 1",
        )
        AnswerOption.objects.create(question=self.q1, text="A", is_correct=True)
        AnswerOption.objects.create(question=self.q1, text="B", position=1)
        self.q2 = Question.objects.create(
            question_set=self.source, kind="word_cloud", text="Frage 2", position=1,
        )
        self.target = QuestionSet.objects.create(room=self.room, title="Ziel")
        self.existing = Question.objects.create(
            question_set=self.target, kind="open_text", text="Bestehende Frage",
        )

    def copy(self, question_ids, target=None):
        return self.client.post(
            f"/api/question-sets/{(target or self.target).pk}/copy-questions/",
            {"question_ids": question_ids},
            content_type="application/json",
        )

    def test_copy_two_questions_appends_in_order(self):
        response = self.copy([self.q1.pk, self.q2.pk])
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json(), {"copied": 2})

        self.target.refresh_from_db()
        self.assertEqual(self.target.questions.count(), 3)
        copies = list(self.target.questions.order_by("position"))
        self.assertEqual(copies[0].pk, self.existing.pk)
        self.assertEqual(copies[1].text, "Frage 1")
        self.assertEqual(copies[1].position, 1)
        self.assertEqual(copies[2].text, "Frage 2")
        self.assertEqual(copies[2].position, 2)

        # Originals in the source set are untouched.
        self.assertEqual(self.source.questions.count(), 2)
        self.assertEqual(Question.objects.get(pk=self.q1.pk).text, "Frage 1")

        # Options were deep-copied: same texts/count, distinct objects.
        copied_q1 = copies[1]
        self.assertEqual(copied_q1.options.count(), 2)
        self.assertNotEqual(
            set(copied_q1.options.values_list("pk", flat=True)),
            set(self.q1.options.values_list("pk", flat=True)),
        )
        self.assertEqual(
            list(copied_q1.options.order_by("position").values_list("text", flat=True)),
            ["A", "B"],
        )

    def test_copy_does_not_bring_votes(self):
        from live.models import ParticipantToken, Run, Vote

        run = Run.objects.create(question_set=self.source)
        token = ParticipantToken.objects.create(room=self.room)
        Vote.objects.create(run=run, question=self.q1, token=token, text="x")

        response = self.copy([self.q1.pk])
        self.assertEqual(response.status_code, 201)
        copy = self.target.questions.order_by("position").last()
        self.assertFalse(copy.votes.exists())
        self.assertTrue(self.q1.votes.exists())

    def test_cannot_copy_from_a_set_one_does_not_own(self):
        foreign_room = Room.objects.create(title="Fremd")
        foreign_room.owners.add(self.other)
        foreign_set = QuestionSet.objects.create(room=foreign_room, title="Fremd")
        foreign_question = Question.objects.create(
            question_set=foreign_set, kind="open_text", text="Geheim",
        )
        response = self.copy([foreign_question.pk])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.target.questions.count(), 1)

    def test_invalid_or_missing_ids_rejected(self):
        response = self.copy([self.q1.pk, 999999])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.target.questions.count(), 1)

    def test_empty_or_non_list_question_ids_rejected(self):
        self.assertEqual(self.copy([]).status_code, 400)
        response = self.client.post(
            f"/api/question-sets/{self.target.pk}/copy-questions/",
            {"question_ids": self.q1.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.target.questions.count(), 1)

    def test_non_integer_ids_rejected(self):
        # A stray string must yield a clean 400, not a 500 from pk__in.
        response = self.copy(["abc"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.target.questions.count(), 1)

    def test_copy_into_live_poll_set_allows_any_kind(self):
        # Regression: a live_poll target (the default type) is unrestricted.
        likert = Question.objects.create(
            question_set=self.source, kind="likert", text="Wie zufrieden?",
        )
        response = self.copy([likert.pk])
        self.assertEqual(response.status_code, 201)
        self.assertTrue(self.target.questions.filter(text="Wie zufrieden?").exists())

    def test_copy_kind_not_allowed_in_self_check_set(self):
        check_set = QuestionSet.objects.create(
            room=self.room, title="Kontrolle", type=QuestionSet.SetType.SELF_CHECK
        )
        likert = Question.objects.create(
            question_set=self.source, kind="likert", text="Wie zufrieden?",
        )
        response = self.copy([likert.pk], target=check_set)
        self.assertEqual(response.status_code, 400)
        self.assertIn("not allowed", response.json()["detail"])
        self.assertEqual(check_set.questions.count(), 0)

    def test_copy_open_text_without_model_solution_into_self_check_set(self):
        # Allowed — the editor warns, it does not block (#75).
        check_set = QuestionSet.objects.create(
            room=self.room, title="Kontrolle", type=QuestionSet.SetType.SELF_CHECK
        )
        open_text = Question.objects.create(
            question_set=self.source, kind="open_text", text="Erkläre X.",
        )
        response = self.copy([open_text.pk], target=check_set)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(check_set.questions.count(), 1)

    def test_copy_open_text_with_model_solution_into_self_check_set(self):
        check_set = QuestionSet.objects.create(
            room=self.room, title="Kontrolle", type=QuestionSet.SetType.SELF_CHECK
        )
        open_text = Question.objects.create(
            question_set=self.source, kind="open_text", text="Erkläre X.",
            model_solution="Weil Y.",
        )
        response = self.copy([open_text.pk], target=check_set)
        self.assertEqual(response.status_code, 201)
        self.assertTrue(check_set.questions.filter(text="Erkläre X.").exists())

    def test_duplicate_carries_model_solution_and_feedback(self):
        from rooms.transfer import duplicate_question
        src = Question.objects.create(
            question_set=self.source, kind="open_text", text="Q",
            model_solution="Paris", participant_feedback=True,
        )
        clone = duplicate_question(src, question_set=self.target, section=None, position=5)
        self.assertEqual(clone.model_solution, "Paris")
        self.assertTrue(clone.participant_feedback)

    @patch("rooms.views.ai.is_enabled", return_value=True)
    def test_copy_open_text_into_self_check_activates_ai(self, _m):
        check_set = QuestionSet.objects.create(
            room=self.room, title="K", type=QuestionSet.SetType.SELF_CHECK
        )
        src = Question.objects.create(
            question_set=self.source, kind="open_text", text="Q", model_solution="Paris",
        )
        resp = self.copy([src.pk], target=check_set)
        self.assertEqual(resp.status_code, 201)
        clone = check_set.questions.get()
        self.assertTrue(clone.ai_evaluate)
        self.assertTrue(clone.participant_feedback)
        self.assertEqual(clone.model_solution, "Paris")

    @patch("rooms.views.ai.is_enabled", return_value=False)
    def test_copy_into_self_check_without_ai_still_sets_feedback(self, _m):
        check_set = QuestionSet.objects.create(
            room=self.room, title="K2", type=QuestionSet.SetType.SELF_CHECK
        )
        src = Question.objects.create(
            question_set=self.source, kind="open_text", text="Q",
        )
        self.copy([src.pk], target=check_set)
        clone = check_set.questions.get()
        self.assertFalse(clone.ai_evaluate)      # no provider → don't enable AI
        self.assertTrue(clone.participant_feedback)


class SearchTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.set_a = QuestionSet.objects.create(room=self.room, title="Photosynthese")
        question = Question.objects.create(
            question_set=self.set_a, kind="single_choice", text="<p>Was ist Chlorophyll?</p>"
        )
        AnswerOption.objects.create(question=question, text="Blattgrün")
        self.set_b = QuestionSet.objects.create(room=self.room, title="Zellbiologie")

    def _search(self, term):
        # These sets are created via bare ORM (setUp, no override, active
        # language "en"), so their content lands in title_en; resolve_
        # translated_text picks whichever language actually holds it rather
        # than hard-coding "en" here.
        payload = self.client.get(f"/api/question-sets/?search={term}").json()
        return [resolve_translated_text(row["title"]) for row in payload["results"]]

    def test_search_title_question_and_answer(self):
        self.assertEqual(self._search("photo"), ["Photosynthese"])
        self.assertEqual(self._search("chlorophyll"), ["Photosynthese"])
        self.assertEqual(self._search("blattgr"), ["Photosynthese"])
        self.assertEqual(self._search("zell"), ["Zellbiologie"])
        self.assertEqual(self._search("gibtesnicht"), [])

    def test_search_no_duplicates(self):
        # Term matches title AND question AND option → still one row.
        question = self.set_a.questions.get()
        question.text = "<p>Photosynthese?</p>"
        question.save()
        AnswerOption.objects.create(question=question, text="Photosynthese")
        self.assertEqual(self._search("photosynthese"), ["Photosynthese"])

    def test_search_finds_content_regardless_of_active_ui_language(self):
        # Regression: Q(title__icontains=q) is rewritten by
        # django-modeltranslation to the *active UI language* column
        # (title_en/title_de). A search request made under an active
        # English UI used to silently search only title_en — missing
        # German-authored content (and vice versa) — even though display
        # of the very same row already falls back to the other language
        # (#33 MR2 follow-up).
        with translation.override("de"):
            QuestionSet.objects.create(room=self.room, title="Deutschlandkunde")
        response = self.client.get(
            "/api/question-sets/?search=deutschland", HTTP_ACCEPT_LANGUAGE="en"
        )
        titles = [
            resolve_translated_text(row["title"]) for row in response.json()["results"]
        ]
        self.assertIn("Deutschlandkunde", titles)

        # Symmetric case: English-authored content (active language is
        # "en" by default outside a request/override, see ApiTestCase)
        # found while searching under an active German UI.
        QuestionSet.objects.create(room=self.room, title="World History")
        response = self.client.get(
            "/api/question-sets/?search=history", HTTP_ACCEPT_LANGUAGE="de"
        )
        titles = [
            resolve_translated_text(row["title"]) for row in response.json()["results"]
        ]
        self.assertIn("World History", titles)


class GlobalSearchTests(ApiTestCase):
    """Start-page search across rooms, sets and questions (/api/search/)."""

    def setUp(self):
        super().setUp()
        self.room.title = "Photosynthese-Vorlesung"
        self.room.save()
        self.set_a = QuestionSet.objects.create(room=self.room, title="Grundlagen")
        question = Question.objects.create(
            question_set=self.set_a, kind="single_choice",
            text="<p>Was ist <strong>Chlorophyll</strong>?</p>",
        )
        AnswerOption.objects.create(question=question, text="Blattgrün")

    def _search(self, term):
        return self.client.get(f"/api/search/?q={term}").json()

    def test_matches_room_set_and_question(self):
        rooms = self._search("photosynth")
        self.assertEqual([resolve_translated_text(r["title"]) for r in rooms["rooms"]],
                         ["Photosynthese-Vorlesung"])
        self.assertEqual([resolve_translated_text(s["title"]) for s in self._search("grundlagen")["sets"]],
                         ["Grundlagen"])
        # Question text is matched and returned as plain text with context.
        questions = self._search("chlorophyll")["questions"]
        self.assertEqual(len(questions), 1)
        self.assertEqual(resolve_translated_text(questions[0]["text"]), "Was ist Chlorophyll?")
        self.assertEqual(resolve_translated_text(questions[0]["set_title"]), "Grundlagen")
        self.assertEqual(
            resolve_translated_text(questions[0]["room_title"]), "Photosynthese-Vorlesung"
        )
        # Answer-option text matches too.
        self.assertEqual(len(self._search("blattgr")["questions"]), 1)

    def test_short_query_returns_nothing(self):
        self.assertEqual(
            self._search("c"), {"rooms": [], "sets": [], "questions": []}
        )

    def test_scoped_to_owned_rooms(self):
        foreign = Room.objects.create(title="Photosynthese-Fremdraum")
        foreign.owners.add(self.other)
        QuestionSet.objects.create(room=foreign, title="Photo-Fremdset")
        result = self._search("photo")
        self.assertNotIn(
            "Photosynthese-Fremdraum", [resolve_translated_text(r["title"]) for r in result["rooms"]]
        )
        self.assertNotIn("Photo-Fremdset", [resolve_translated_text(s["title"]) for s in result["sets"]])

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get("/api/search/?q=photo").status_code, 403)

    def test_search_finds_content_regardless_of_active_ui_language(self):
        # Same regression as QuestionSetViewSet's search (#33 MR2
        # follow-up): a German-authored room/set must be found by a
        # search request under an active English UI, not just under
        # German.
        with translation.override("de"):
            Room.objects.create(title="Deutschlandkunde-Vorlesung").owners.add(
                self.owner
            )
            QuestionSet.objects.create(
                room=self.room, title="Nur auf Deutsch verfasst"
            )
        response = self.client.get(
            "/api/search/?q=deutschlandkunde", HTTP_ACCEPT_LANGUAGE="en"
        )
        self.assertEqual(
            [resolve_translated_text(r["title"]) for r in response.json()["rooms"]],
            ["Deutschlandkunde-Vorlesung"],
        )
        response = self.client.get(
            "/api/search/?q=verfasst", HTTP_ACCEPT_LANGUAGE="en"
        )
        self.assertEqual(
            [resolve_translated_text(s["title"]) for s in response.json()["sets"]],
            ["Nur auf Deutsch verfasst"],
        )

    def test_returns_language_maps_not_the_active_language(self):
        # #300: titles/texts are {de, en} maps, independent of the request's
        # active language, so the client shows them in its UI language.
        room = Room.objects.create(title_de="Raum DE", title_en="Room EN")
        room.owners.add(self.owner)
        qset = QuestionSet.objects.create(room=room, title_de="Satz DE", title_en="Set EN")
        Question.objects.create(
            question_set=qset, kind="single_choice",
            text_de="<p>Frage zu Zebras</p>", text_en="",
        )
        for lang in ("de", "en"):
            result = self.client.get("/api/search/?q=zebra", HTTP_ACCEPT_LANGUAGE=lang).json()
            [question] = result["questions"]
            self.assertEqual(question["text"], {"de": "Frage zu Zebras", "en": ""})
            self.assertEqual(question["set_title"], {"de": "Satz DE", "en": "Set EN"})
            self.assertEqual(question["room_title"], {"de": "Raum DE", "en": "Room EN"})
        result = self.client.get("/api/search/?q=raum", HTTP_ACCEPT_LANGUAGE="en").json()
        self.assertIn({"de": "Raum DE", "en": "Room EN"}, [r["title"] for r in result["rooms"]])


AI_ON = {
    "AI_PROVIDER": "litellm", "AI_BASE_URL": "https://llm.test/v1",
    "AI_API_KEY": "k", "AI_MODEL": "m",
}


class AiEditorTests(ApiTestCase):
    """AI distractor/rephrase actions on a question (chat_json mocked)."""

    def setUp(self):
        super().setUp()
        from unittest import mock

        from django.test import override_settings
        self.mock = mock
        self.override_settings = override_settings
        qs = QuestionSet.objects.create(room=self.room, title="T")
        self.question = Question.objects.create(
            question_set=qs, kind="single_choice", text="<p>Was ist 2+2?</p>"
        )
        AnswerOption.objects.create(question=self.question, text="4", is_correct=True)
        AnswerOption.objects.create(question=self.question, text="5")

    def test_distractors_disabled_returns_503(self):
        # Force AI off (the dev container may have a real .env configured).
        with self.override_settings(AI_PROVIDER="none", AI_BASE_URL="", AI_API_KEY="", AI_MODEL=""):
            r = self.client.post(f"/api/questions/{self.question.pk}/ai-distractors/")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["detail"], "AI is not configured.")

    def test_distractors_validates_and_dedupes(self):
        reply = {"distractors": ["4", "6", "6", "sieben", ""]}  # 4 exists, 6 dup, "" empty
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.ai.chat_json", return_value=reply
        ):
            r = self.client.post(
                f"/api/questions/{self.question.pk}/ai-distractors/",
                {
                    "count": 3,
                    "text": "Was ist 2+2?",  # live editor text (may be unsaved)
                    "options": [
                        {"text": "4", "is_correct": True},
                        {"text": "5", "is_correct": False},
                    ],
                },
                content_type="application/json",
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["distractors"], ["6", "sieben"])

    def test_rephrase_returns_variants(self):
        reply = {"variants": ["Wie viel ist 2+2?", "2 plus 2 ergibt?"]}
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.ai.chat_json", return_value=reply
        ):
            r = self.client.post(f"/api/questions/{self.question.pk}/ai-rephrase/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["variants"]), 2)

    def test_ai_error_returns_502(self):
        from basicbar_integrations.ai import AIError

        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.ai.chat_json", side_effect=AIError("boom")
        ):
            r = self.client.post(f"/api/questions/{self.question.pk}/ai-rephrase/")
        self.assertEqual(r.status_code, 502)


class AiEditorSetScopedTests(ApiTestCase):
    """Set-scoped AI distractor/rephrase actions for a question that hasn't
    been saved yet (still being created in the editor, no question id)."""

    def setUp(self):
        super().setUp()
        from unittest import mock

        from django.test import override_settings
        self.mock = mock
        self.override_settings = override_settings
        self.question_set = QuestionSet.objects.create(room=self.room, title="T")

    def test_distractors_disabled_returns_503(self):
        with self.override_settings(AI_PROVIDER="none", AI_BASE_URL="", AI_API_KEY="", AI_MODEL=""):
            r = self.client.post(
                f"/api/question-sets/{self.question_set.pk}/ai-distractors/"
            )
        self.assertEqual(r.status_code, 503)

    def test_distractors_uses_draft_body(self):
        reply = {"distractors": ["4", "6", "6", "sieben", ""]}
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.ai.chat_json", return_value=reply
        ):
            r = self.client.post(
                f"/api/question-sets/{self.question_set.pk}/ai-distractors/",
                {
                    "count": 3,
                    "text": "Was ist 2+2?",
                    "options": [
                        {"text": "4", "is_correct": True},
                        {"text": "5", "is_correct": False},
                    ],
                },
                content_type="application/json",
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["distractors"], ["6", "sieben"])

    def test_rephrase_uses_draft_body(self):
        reply = {"variants": ["Wie viel ist 2+2?", "2 plus 2 ergibt?"]}
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.ai.chat_json", return_value=reply
        ):
            r = self.client.post(
                f"/api/question-sets/{self.question_set.pk}/ai-rephrase/",
                {"text": "Was ist 2+2?"},
                content_type="application/json",
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["variants"]), 2)

    def test_rephrase_without_text_returns_400(self):
        with self.override_settings(**AI_ON):
            r = self.client.post(
                f"/api/question-sets/{self.question_set.pk}/ai-rephrase/",
                {"text": ""},
                content_type="application/json",
            )
        self.assertEqual(r.status_code, 400)

    def test_non_owner_cannot_use_set_scoped_actions(self):
        self.client.force_login(self.other)
        with self.override_settings(**AI_ON):
            r = self.client.post(
                f"/api/question-sets/{self.question_set.pk}/ai-distractors/",
                {"text": "Was ist 2+2?"},
                content_type="application/json",
            )
        self.assertEqual(r.status_code, 404)


class V21TransferTests(ApiTestCase):
    def test_export_import_keeps_v21_fields(self):
        question_set = QuestionSet.objects.create(
            room=self.room, title_de="V2", open_on_show=True,
            show_results_to_participants=True,
            license="copyright", license_holder="Dr. Muster",
        )
        Question.objects.create(
            question_set=question_set, kind="open_text",
            text_de="<p>Feedback?</p>", time_limit=90,
        )
        export = self.client.get(
            f"/api/question-sets/{question_set.pk}/export/"
        ).json()
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", export,
            content_type="application/json",
        )
        imported = QuestionSet.objects.get(pk=response.json()["id"])
        self.assertTrue(imported.open_on_show)
        self.assertTrue(imported.show_results_to_participants)
        self.assertEqual(imported.license, "copyright")
        self.assertEqual(imported.license_holder, "Dr. Muster")
        question = imported.questions.get()
        self.assertEqual(question.kind, "open_text")
        self.assertEqual(question.time_limit, 90)

    def test_export_import_keeps_wordcloud_max_answers(self):
        # #76: the per-participant word-cloud cap survives export → import.
        question_set = QuestionSet.objects.create(room=self.room, title_de="WC")
        Question.objects.create(
            question_set=question_set, kind="word_cloud",
            text_de="<p>Stichwort?</p>", allow_multiple=True,
            wordcloud_max_answers=3,
        )
        export = self.client.get(
            f"/api/question-sets/{question_set.pk}/export/"
        ).json()
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", export,
            content_type="application/json",
        )
        imported = QuestionSet.objects.get(pk=response.json()["id"])
        self.assertEqual(imported.questions.get().wordcloud_max_answers, 3)

    def test_wordcloud_merge_settings_roundtrip(self):
        # Consolidation switches survive the serializer, export → import
        # and duplication.
        question_set = QuestionSet.objects.create(room=self.room, title_de="WC")
        created = self.client.post(
            "/api/questions/",
            {
                "question_set": question_set.pk, "kind": "word_cloud",
                "text": "<p>Stichwort?</p>", "options": [],
                "wordcloud_merge_variants": False,
                "wordcloud_merge_synonyms": False,
                "wordcloud_merge_concepts": True,
            },
            content_type="application/json",
        )
        self.assertEqual(created.status_code, 201)
        body = created.json()
        self.assertFalse(body["wordcloud_merge_variants"])
        self.assertFalse(body["wordcloud_merge_synonyms"])
        self.assertTrue(body["wordcloud_merge_concepts"])
        source = Question.objects.get(pk=body["id"])

        export = self.client.get(
            f"/api/question-sets/{question_set.pk}/export/"
        ).json()
        self.assertFalse(export["questions"][0]["wordcloud_merge_variants"])
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", export,
            content_type="application/json",
        )
        imported = QuestionSet.objects.get(pk=response.json()["id"]).questions.get()
        self.assertFalse(imported.wordcloud_merge_variants)
        self.assertFalse(imported.wordcloud_merge_synonyms)
        self.assertTrue(imported.wordcloud_merge_concepts)

        from rooms.transfer import duplicate_question
        clone = duplicate_question(
            source, question_set=question_set, section=None, position=9
        )
        self.assertFalse(clone.wordcloud_merge_variants)
        self.assertFalse(clone.wordcloud_merge_synonyms)
        self.assertTrue(clone.wordcloud_merge_concepts)

    def test_grouping_use_solution_roundtrip(self):
        # Serializer, export → import (missing → default on) and duplication.
        question_set = QuestionSet.objects.create(room=self.room, title_de="FT")
        created = self.client.post(
            "/api/questions/",
            {
                "question_set": question_set.pk, "kind": "open_text",
                "text": "<p>Warum?</p>", "options": [],
                "model_solution": "Darum",
                "wordcloud_grouping_use_solution": False,
            },
            content_type="application/json",
        )
        self.assertEqual(created.status_code, 201)
        self.assertFalse(created.json()["wordcloud_grouping_use_solution"])
        source = Question.objects.get(pk=created.json()["id"])
        self.assertFalse(source.wordcloud_grouping_use_solution)

        export = self.client.get(
            f"/api/question-sets/{question_set.pk}/export/"
        ).json()
        self.assertFalse(export["questions"][0]["wordcloud_grouping_use_solution"])
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", export,
            content_type="application/json",
        )
        imported = QuestionSet.objects.get(pk=response.json()["id"]).questions.get()
        self.assertFalse(imported.wordcloud_grouping_use_solution)

        export["questions"][0].pop("wordcloud_grouping_use_solution")
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", export,
            content_type="application/json",
        )
        imported = QuestionSet.objects.get(pk=response.json()["id"]).questions.get()
        self.assertTrue(imported.wordcloud_grouping_use_solution)

        from rooms.transfer import duplicate_question
        clone = duplicate_question(
            source, question_set=question_set, section=None, position=9
        )
        self.assertFalse(clone.wordcloud_grouping_use_solution)

    def test_import_defaults_wordcloud_merge_settings_when_missing(self):
        question_set = QuestionSet.objects.create(room=self.room, title_de="WC")
        Question.objects.create(
            question_set=question_set, kind="word_cloud", text_de="<p>W?</p>",
        )
        export = self.client.get(
            f"/api/question-sets/{question_set.pk}/export/"
        ).json()
        for key in (
            "wordcloud_merge_variants", "wordcloud_merge_synonyms",
            "wordcloud_merge_concepts",
        ):
            export["questions"][0].pop(key, None)
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", export,
            content_type="application/json",
        )
        imported = QuestionSet.objects.get(pk=response.json()["id"]).questions.get()
        self.assertTrue(imported.wordcloud_merge_variants)
        self.assertTrue(imported.wordcloud_merge_synonyms)
        self.assertFalse(imported.wordcloud_merge_concepts)

    def test_likert_question_with_options_is_valid(self):
        question_set = QuestionSet.objects.create(room=self.room, title="L")
        response = self.client.post(
            "/api/questions/",
            {
                "question_set": question_set.pk,
                "kind": "likert",
                "text": "<p>Das Tempo passt.</p>",
                "time_limit": 60,
                "options": [{"text": "Stimme zu", "is_correct": False}],
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["time_limit"], 60)

    def test_likert_endpoints_are_bilingual_and_blank_middles_ok(self):
        qs = QuestionSet.objects.create(room=self.room, title="L")
        resp = self.client.post(
            "/api/questions/",
            {
                "question_set": qs.pk,
                "kind": "likert",
                "text": {"de": "Wie geht es dir?", "en": "How are you?"},
                "options": [
                    {"text": {"de": "Schlecht", "en": "Bad"}},
                    {"text": {"de": "", "en": ""}},
                    {"text": {"de": "", "en": ""}},
                    {"text": {"de": "", "en": ""}},
                    {"text": {"de": "Gut", "en": "Good"}},
                ],
            },
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)
        opts = list(
            AnswerOption.objects.filter(question_id=resp.json()["id"]).order_by("position")
        )
        self.assertEqual(len(opts), 5)
        self.assertEqual(opts[0].text_de, "Schlecht")
        self.assertEqual(opts[0].text_en, "Bad")
        self.assertEqual(opts[4].text_en, "Good")
        # A blank map entry is normalized to None at the model level (shared
        # TranslatedMapMixin behavior, common/i18n_fields.py); the API read
        # path (translated_map) still exposes it as "" to clients.
        self.assertIsNone(opts[2].text_de)

    def test_open_text_rejects_options(self):
        question_set = QuestionSet.objects.create(room=self.room, title="T")
        response = self.client.post(
            "/api/questions/",
            {
                "question_set": question_set.pk,
                "kind": "open_text",
                "text": "<p>Feedback?</p>",
                "options": [{"text": "x", "is_correct": False}],
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)


class SharingTests(ApiTestCase):
    """v2 "Teilen & Zusammenarbeit": co-owners, copy link, license."""

    def setUp(self):
        super().setUp()
        self.other.email = "eve@uni.example"
        self.other.first_name = "Eve"
        self.other.save()
        self.question_set = QuestionSet.objects.create(
            room=self.room, title_de="Termin 1", license="cc-by"
        )
        question = Question.objects.create(
            question_set=self.question_set,
            kind=Question.Kind.SINGLE_CHOICE,
            text="<p>2+2?</p>",
        )
        AnswerOption.objects.create(question=question, text="4", is_correct=True)

    # -- co-owners ----------------------------------------------------------

    def test_add_owner_by_username_and_email(self):
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/owners/", {"user": "eve"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.other, self.room.owners.all())
        # Adding again (now by e-mail) stays idempotent.
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/owners/", {"user": "EVE@uni.example"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.room.owners.count(), 2)
        names = {o["username"] for o in response.json()["owners"]}
        self.assertEqual(names, {"frank", "eve"})

    def test_add_unknown_user_404(self):
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/owners/", {"user": "unknown"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            response.json()["detail"],
            "No person found with this username/e-mail (they must have signed "
            "in at least once).",
        )

    def test_co_owner_gets_full_access(self):
        self.room.owners.add(self.other)
        self.client.force_login(self.other)
        response = self.client.get(f"/api/rooms/{self.room.pk}/")
        self.assertEqual(response.status_code, 200)
        response = self.client.get(f"/api/question-sets/{self.question_set.pk}/")
        self.assertEqual(response.status_code, 200)

    def test_remove_owner_and_last_owner_guard(self):
        self.room.owners.add(self.other)
        response = self.client.delete(
            f"/api/rooms/{self.room.pk}/owners/{self.other.pk}/"
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.other, self.room.owners.all())
        response = self.client.delete(
            f"/api/rooms/{self.room.pk}/owners/{self.owner.pk}/"
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "The last owner cannot be removed.")
        self.assertIn(self.owner, self.room.owners.all())

    def test_non_owner_cannot_manage_owners(self):
        self.client.force_login(self.other)
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/owners/", {"user": "eve"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)

    # -- copy link ----------------------------------------------------------

    def share(self, enabled=True):
        return self.client.post(
            f"/api/question-sets/{self.question_set.pk}/share/",
            {"enabled": enabled},
            content_type="application/json",
        )

    def test_share_toggle(self):
        token = self.share().json()["share_token"]
        self.assertTrue(token)
        # Enabling again keeps the same token (links stay stable).
        self.assertEqual(self.share().json()["share_token"], token)
        self.assertIsNone(self.share(enabled=False).json()["share_token"])

    def test_shared_preview_for_any_logged_in_user(self):
        token = self.share().json()["share_token"]
        self.client.force_login(self.other)
        response = self.client.get(f"/api/shared/{token}/")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["title"], "Termin 1")
        self.assertEqual(payload["license"], "cc-by")
        self.assertEqual(payload["question_count"], 1)
        self.assertEqual(payload["questions"][0]["text"], "2+2?")

    def test_shared_preview_requires_login(self):
        token = self.share().json()["share_token"]
        self.client.logout()
        response = self.client.get(f"/api/shared/{token}/")
        self.assertEqual(response.status_code, 403)

    def test_disabled_link_is_gone(self):
        token = self.share().json()["share_token"]
        self.share(enabled=False)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(f"/api/shared/{token}/").status_code, 404)

    def test_copy_into_own_room(self):
        token = self.share().json()["share_token"]
        self.client.force_login(self.other)
        their_room = Room.objects.create(title="Eves Raum")
        their_room.owners.add(self.other)
        response = self.client.post(
            f"/api/shared/{token}/copy/", {"room": their_room.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        clone = QuestionSet.objects.get(pk=response.json()["id"])
        self.assertEqual(clone.room, their_room)
        self.assertEqual(clone.license, "cc-by")   # license travels with the copy
        self.assertIsNone(clone.share_token)       # the link does not
        self.assertEqual(clone.questions.count(), 1)

    def test_copy_requires_own_target_room(self):
        token = self.share().json()["share_token"]
        self.client.force_login(self.other)
        response = self.client.post(
            f"/api/shared/{token}/copy/", {"room": self.room.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_export_includes_license(self):
        response = self.client.get(
            f"/api/question-sets/{self.question_set.pk}/export/"
        )
        self.assertEqual(response.json()["license"], "cc-by")
        # …and import restores it (invalid values are dropped).
        data = response.json()
        imported = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", data,
            content_type="application/json",
        )
        self.assertEqual(
            QuestionSet.objects.get(pk=imported.json()["id"]).license, "cc-by"
        )


class MoveQuestionTests(ApiTestCase):
    """v2: move a question into another of the user's sets."""

    def setUp(self):
        super().setUp()
        self.source = QuestionSet.objects.create(room=self.room, title="Quelle")
        self.target = QuestionSet.objects.create(room=self.room, title="Ziel")
        self.existing = Question.objects.create(
            question_set=self.target, kind=Question.Kind.SINGLE_CHOICE, position=0
        )
        self.question = Question.objects.create(
            question_set=self.source, kind=Question.Kind.SINGLE_CHOICE, position=0
        )

    def move(self, target_id):
        return self.client.post(
            f"/api/questions/{self.question.pk}/move/",
            {"question_set": target_id},
            content_type="application/json",
        )

    def test_move_appends_to_target(self):
        response = self.move(self.target.pk)
        self.assertEqual(response.status_code, 200)
        self.question.refresh_from_db()
        self.assertEqual(self.question.question_set, self.target)
        self.assertEqual(self.question.position, 1)  # after the existing question
        self.assertEqual(self.source.questions.count(), 0)

    def test_move_to_foreign_set_rejected(self):
        foreign_room = Room.objects.create(title="Fremd")
        foreign_room.owners.add(self.other)
        foreign_set = QuestionSet.objects.create(room=foreign_room, title="Fremd")
        self.assertEqual(self.move(foreign_set.pk).status_code, 400)
        self.question.refresh_from_db()
        self.assertEqual(self.question.question_set, self.source)

    def test_move_with_votes_blocked(self):
        from live.models import ParticipantToken, Run, Vote

        run = Run.objects.create(question_set=self.source)
        token = ParticipantToken.objects.create(room=self.room)
        Vote.objects.create(run=run, question=self.question, token=token, text="x")
        response = self.move(self.target.pk)
        self.assertEqual(response.status_code, 409)
        self.question.refresh_from_db()
        self.assertEqual(self.question.question_set, self.source)

    def test_move_to_same_set_is_noop(self):
        response = self.move(self.source.pk)
        self.assertEqual(response.status_code, 200)
        self.question.refresh_from_db()
        self.assertEqual(self.question.position, 0)


class UniqueTitleTests(ApiTestCase):
    """Review feedback: unique names per scope, dated defaults for blanks."""

    def create_room(self, title=""):
        return self.client.post(
            "/api/rooms/", {"title": title}, content_type="application/json"
        )

    def create_set(self, title="", room=None):
        return self.client.post(
            "/api/question-sets/",
            {"room": (room or self.room).pk, "title": title},
            content_type="application/json",
        )

    def test_blank_room_title_gets_dated_default(self):
        response = self.create_room()
        self.assertEqual(response.status_code, 201)
        # title is a {"de","en"} map (#33 MR2); the default is generated in
        # BOTH languages (#19) so it reads naturally whatever the UI language.
        title = response.json()["title"]
        self.assertTrue(title["de"].startswith("Unbenannter Raum vom "))
        self.assertTrue(title["en"].startswith("Unnamed room from "))
        # A second untitled room in the same minute gets a suffix, mirrored
        # across both languages.
        second = self.create_room().json()["title"]
        self.assertNotEqual(second["de"], title["de"])
        self.assertNotEqual(second["en"], title["en"])
        self.assertTrue(second["de"].startswith("Unbenannter Raum vom "))
        self.assertTrue(second["en"].startswith("Unnamed room from "))

    def test_duplicate_room_title_rejected_per_user(self):
        self.assertEqual(self.create_room("Bio 101").status_code, 400)  # exists
        # Another user may use the same room name.
        self.client.force_login(self.other)
        self.assertEqual(self.create_room("Bio 101").status_code, 201)

    def test_room_rename_conflict_rejected_but_self_ok(self):
        other_room = Room.objects.create(title="Chemie")
        other_room.owners.add(self.owner)
        response = self.client.patch(
            f"/api/rooms/{other_room.pk}/", {"title": "bio 101"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)  # case-insensitive clash
        response = self.client.patch(
            f"/api/rooms/{other_room.pk}/", {"title": "Chemie"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)  # own name is fine

    def test_blank_set_title_gets_dated_default(self):
        response = self.create_set()
        self.assertEqual(response.status_code, 201)
        title = response.json()["title"]
        self.assertTrue(title["de"].startswith("Unbenanntes Fragenset vom "))
        self.assertTrue(title["en"].startswith("Unnamed question set from "))

    def test_duplicate_set_title_rejected_within_room_only(self):
        self.assertEqual(self.create_set("Termin 1").status_code, 201)
        self.assertEqual(self.create_set("termin 1").status_code, 400)
        other_room = Room.objects.create(title="Chemie")
        other_room.owners.add(self.owner)
        # Same set name in a different room is fine.
        self.assertEqual(self.create_set("Termin 1", room=other_room).status_code, 201)

    def test_duplicate_copies_get_numbered_suffix(self):
        self.create_set("Termin 1")  # legacy string -> title_de (canonical)
        original = QuestionSet.objects.get(title_de="Termin 1")
        # The "duplicate" API action derives the "(Kopie)" suffix from the
        # bare accessor (active UI language "en" during the request,
        # falling back to the canonical "de" since title_en is blank here)
        # and duplicate_set() applies it to the canonical column only (#33
        # MR2 Task 6) — resolve the response map rather than assuming a
        # language, since the (blank) English side never gets the suffix.
        first = self.client.post(
            f"/api/question-sets/{original.pk}/duplicate/", {},
            content_type="application/json",
        ).json()["title"]
        second = self.client.post(
            f"/api/question-sets/{original.pk}/duplicate/", {},
            content_type="application/json",
        ).json()["title"]
        self.assertEqual(resolve_translated_text(first), "Termin 1 (Kopie)")
        self.assertEqual(resolve_translated_text(second), "Termin 1 (Kopie) (2)")

    def test_import_collision_gets_suffix(self):
        self.create_set("Termin 1")  # legacy string -> title_de (canonical)
        original = QuestionSet.objects.get(title_de="Termin 1")
        export = self.client.get(
            f"/api/question-sets/{original.pk}/export/"
        ).json()
        imported = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", export,
            content_type="application/json",
        ).json()
        # Fixed in #33 MR2 Task 6: _unique_in_room() now dedupes on the
        # canonical (title_de) column instead of the bare, active-language
        # accessor, so importing the same set's export back into the same
        # room is correctly recognized as a collision and gets a numbered
        # suffix — like same-language collisions, which the serializers'
        # own uniqueness checks (validate()) already caught (see
        # test_duplicate_set_title_rejected_within_room_only).
        self.assertEqual(resolve_translated_text(imported["title"]), "Termin 1 (2)")


class OptionImageTests(ApiTestCase):
    """v2: optional image per answer option (relative /media/ URL only)."""

    def setUp(self):
        super().setUp()
        # Canonical (de) explicitly, not the bare accessor: this fixture is
        # used with import_set() directly below, which requires a canonical
        # title (#33 MR2 Task 6).
        self.question_set = QuestionSet.objects.create(room=self.room, title_de="T")

    def create_question(self, image):
        return self.client.post(
            "/api/questions/",
            {
                "question_set": self.question_set.pk,
                "kind": "single_choice",
                "text": "<p>Bild?</p>",
                "options": [
                    {"text": "A", "image": image, "is_correct": True},
                    {"text": "B", "is_correct": False},
                ],
            },
            content_type="application/json",
        )

    def test_media_url_is_stored(self):
        response = self.create_question("/media/question-images/2026/07/a.png")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.json()["options"][0]["image"],
            "/media/question-images/2026/07/a.png",
        )

    def test_foreign_urls_are_dropped(self):
        for bad in [
            "https://evil.example/x.png",
            "//evil.example/x.png",
            "/media/../secret.txt",
            "data:image/png;base64,AAAA",
        ]:
            response = self.create_question(bad)
            self.assertEqual(response.status_code, 201, bad)
            self.assertEqual(response.json()["options"][0]["image"], "", bad)

    def test_image_travels_with_duplicate_and_export(self):
        self.create_question("/media/question-images/2026/07/a.png")
        from .transfer import duplicate_set, export_set, import_set

        clone = duplicate_set(self.question_set, self.room)
        self.assertEqual(
            clone.questions.first().options.first().image,
            "/media/question-images/2026/07/a.png",
        )
        data = export_set(self.question_set)
        self.assertEqual(
            data["questions"][0]["options"][0]["image"],
            "/media/question-images/2026/07/a.png",
        )
        data["questions"][0]["options"][0]["image"] = "https://evil.example/x.png"
        imported = import_set(self.room, data)
        self.assertEqual(imported.questions.first().options.first().image, "")

    def test_live_payload_includes_image(self):
        self.create_question("/media/question-images/2026/07/a.png")
        from live.models import Run

        question = self.question_set.questions.first()
        Run.objects.create(
            question_set=self.question_set,
            phase=Run.Phase.OPEN,
            active_question=question,
        )
        from live.state import build_payloads

        payload = build_payloads(self.room)
        options = payload["participant"]["question"]["options"]
        self.assertEqual(options[0]["image"], "/media/question-images/2026/07/a.png")
        self.assertNotIn("image", options[1])  # empty images stay out


class EmbeddedImageTransferTests(ApiTestCase):
    """#290: the JSON export embeds referenced uploads as base64; the import
    stores them as new uploads of the importing person and rewrites the
    references."""

    def setUp(self):
        import shutil
        import tempfile

        from django.test import override_settings

        super().setUp()
        media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media_root, ignore_errors=True)
        media = override_settings(MEDIA_ROOT=media_root)
        media.enable()
        self.addCleanup(media.disable)

    def _png_bytes(self, color="green"):
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8), color).save(buffer, format="PNG")
        return buffer.getvalue()

    def _upload(self, name="bild.png", color="green"):
        buffer = io.BytesIO(self._png_bytes(color))
        buffer.name = name
        response = self.client.post("/api/images/", {"file": buffer})
        self.assertEqual(response.status_code, 201)
        return response.json()["url"]

    def _set_with_images(self):
        q_url = self._upload("frage.png", "green")
        o_url = self._upload("option.png", "red")
        d_url = self._upload("set.png", "blue")
        s_url = self._upload("abschnitt.png", "yellow")
        qset = QuestionSet.objects.create(
            room=self.room, title_de="Bilder",
            description_de=f'<p>Set</p><img src="{d_url}" alt="">',
        )
        section = Section.objects.create(
            question_set=qset, title_de="A",
            description_de=f'<p>Abschnitt</p><img src="{s_url}" alt="">',
        )
        question = Question.objects.create(
            question_set=qset, kind="single_choice", section=section,
            text_de=(
                f'<p>Frage</p><img src="{q_url}" alt="">'
                '<img src="/media/question-images/2020/01/fehlt.webp" alt="">'
                '<img src="/media/../../etc/passwd" alt="">'
            ),
            text_en=f'<p>Question</p><img src="{q_url}" alt="">',
        )
        AnswerOption.objects.create(question=question, text_de="A", image=o_url)
        AnswerOption.objects.create(
            question=question, text_de="B", image="/media/questions/legacy.png",
            position=1,
        )
        # Written past the sanitizer on purpose: never embedded either way.
        AnswerOption.objects.create(
            question=question, text_de="C", image="https://evil.example/x.png",
            position=2,
        )
        question.text_en += '<img src="https://evil.example/y.png" alt="">'
        question.save(update_fields=["text_en"])
        return qset, {"question": q_url, "option": o_url, "set": d_url, "section": s_url}

    def test_export_embeds_referenced_uploads(self):
        import base64

        qset, urls = self._set_with_images()
        data = self.client.get(f"/api/question-sets/{qset.pk}/export/").json()
        self.assertEqual(data["format"], "abstimmbar-set-v3")
        self.assertEqual(set(data["images"]), set(urls.values()))
        entry = data["images"][urls["question"]]
        self.assertEqual(entry["content_type"], "image/webp")
        stored = UploadedImage.objects.get(file=urls["question"][len("/media/"):])
        with stored.file.open("rb") as fh:
            self.assertEqual(base64.b64decode(entry["data"]), fh.read())
        # The content keeps its paths as references.
        self.assertIn(urls["question"], data["questions"][0]["text"]["de"])
        self.assertEqual(data["questions"][0]["options"][0]["image"], urls["option"])

    def test_export_skips_unknown_external_and_traversal_srcs(self):
        qset, _ = self._set_with_images()
        with patch("builtins.open", wraps=open) as opened:
            data = self.client.get(f"/api/question-sets/{qset.pk}/export/").json()
        self.assertNotIn("/media/question-images/2020/01/fehlt.webp", data["images"])
        self.assertNotIn("/media/questions/legacy.png", data["images"])
        self.assertNotIn("/media/../../etc/passwd", data["images"])
        self.assertNotIn("https://evil.example/x.png", data["images"])
        self.assertNotIn("https://evil.example/y.png", data["images"])
        self.assertFalse(
            any("passwd" in str(call.args[0]) for call in opened.call_args_list if call.args)
        )

    def test_export_skips_db_row_without_file(self):
        url = self._upload("weg.png")
        uploaded = UploadedImage.objects.get(file=url[len("/media/"):])
        uploaded.file.storage.delete(uploaded.file.name)
        qset = QuestionSet.objects.create(room=self.room, title_de="Weg")
        Question.objects.create(
            question_set=qset, kind="single_choice",
            text_de=f'<p>x</p><img src="{url}" alt="">',
        )
        data = self.client.get(f"/api/question-sets/{qset.pk}/export/").json()
        self.assertEqual(data["images"], {})

    def test_import_into_other_users_room_creates_images_and_rewrites(self):
        qset, urls = self._set_with_images()
        data = self.client.get(f"/api/question-sets/{qset.pk}/export/").json()
        before = set(UploadedImage.objects.values_list("pk", flat=True))

        self.client.force_login(self.other)
        target = Room.objects.create(title="Andere Instanz")
        target.owners.add(self.other)
        response = self.client.post(
            f"/api/rooms/{target.pk}/import-set/", data, content_type="application/json"
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(response.json()["images_imported"], 4)
        self.assertEqual(response.json()["images_skipped"], 0)

        new_images = UploadedImage.objects.exclude(pk__in=before)
        self.assertEqual(new_images.count(), 4)
        self.assertTrue(all(img.uploader == self.other for img in new_images))
        new_urls = {img.file.url for img in new_images}
        self.assertTrue(new_urls.isdisjoint(urls.values()))

        imported = QuestionSet.objects.get(pk=response.json()["id"])
        question = imported.questions.get()
        option_a = question.options.get(text_de="A")
        self.assertIn(option_a.image, new_urls)
        self.assertEqual(
            question.options.get(text_de="B").image, "/media/questions/legacy.png"
        )
        for html_value in (
            imported.description_de,
            imported.sections.get().description_de,
            question.text_de,
            question.text_en,
        ):
            for old in urls.values():
                self.assertNotIn(old, html_value)
        # The same src in two languages maps to one new upload.
        de_src = re.search(r'<img src="([^"]+)"', question.text_de).group(1)
        en_src = re.search(r'<img src="([^"]+)"', question.text_en).group(1)
        self.assertEqual(de_src, en_src)
        self.assertIn(de_src, new_urls)
        # References without an embedded image stay as they are.
        self.assertIn("/media/question-images/2020/01/fehlt.webp", question.text_de)

    def _credited_set(self):
        url = self._upload("credit.png")
        stored = UploadedImage.objects.get(file=url[len("/media/"):])
        stored.credit_author = "Ada"
        stored.credit_title = "Bild"
        stored.credit_source = "https://example.org/b"
        stored.credit_license = "cc-by"
        stored.credit_license_version = "4.0"
        stored.credit_license_text = "x"
        stored.save()
        qset = QuestionSet.objects.create(room=self.room, title_de="Credit")
        Question.objects.create(
            question_set=qset, kind="single_choice",
            text_de=f'<p>x</p><img src="{url}" alt="">',
        )
        return qset, url

    def _import_new(self, data):
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", data, content_type="application/json"
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        text = QuestionSet.objects.get(pk=response.json()["id"]).questions.get().text_de
        src = re.search(r'<img src="([^"]+)"', text).group(1)
        return UploadedImage.objects.get(file=src[len("/media/"):])

    def test_export_includes_credit(self):
        qset, url = self._credited_set()
        data = self.client.get(f"/api/question-sets/{qset.pk}/export/").json()
        self.assertEqual(
            data["images"][url]["credit"],
            {"author": "Ada", "title": "Bild", "source": "https://example.org/b",
             "license": "cc-by", "version": "4.0", "text": "x"},
        )

    def test_title_only_credit_round_trips(self):
        """M7: a credit without author/license (not "has credit") still
        travels with the export."""
        qset, url = self._credited_set()
        UploadedImage.objects.filter(file=url[len("/media/"):]).update(
            credit_author="", credit_license="", credit_license_version="",
            credit_license_text="", credit_source="",
        )
        data = self.client.get(f"/api/question-sets/{qset.pk}/export/").json()
        self.assertEqual(data["images"][url]["credit"]["title"], "Bild")
        new = self._import_new(data)
        self.assertEqual((new.credit_title, new.credit_author), ("Bild", ""))

    def test_export_omits_credit_when_empty(self):
        qset, _ = self._set_with_images()
        data = self.client.get(f"/api/question-sets/{qset.pk}/export/").json()
        self.assertTrue(all("credit" not in e for e in data["images"].values()))

    def test_import_applies_credit(self):
        qset, _ = self._credited_set()
        data = self.client.get(f"/api/question-sets/{qset.pk}/export/").json()
        new = self._import_new(data)
        self.assertEqual(
            (new.credit_author, new.credit_title, new.credit_source,
             new.credit_license, new.credit_license_version, new.credit_license_text),
            ("Ada", "Bild", "https://example.org/b", "cc-by", "4.0", "x"),
        )

    def test_import_ignores_invalid_credit_fields(self):
        qset, url = self._credited_set()
        data = self.client.get(f"/api/question-sets/{qset.pk}/export/").json()
        data["images"][url]["credit"].update(
            source="javascript:x", license="bogus", version="1.2.3", extra="y"
        )
        new = self._import_new(data)
        self.assertEqual(new.credit_source, "")
        self.assertEqual(new.credit_license, "")
        self.assertEqual(new.credit_license_version, "")
        self.assertEqual(new.credit_author, "Ada")
        self.assertEqual(new.credit_title, "Bild")

    def test_import_ignores_non_dict_credit(self):
        qset, url = self._credited_set()
        data = self.client.get(f"/api/question-sets/{qset.pk}/export/").json()
        data["images"][url]["credit"] = "nope"
        new = self._import_new(data)
        self.assertEqual(new.credit_author, "")

    def test_legacy_entry_without_credit_ok(self):
        qset, url = self._credited_set()
        data = self.client.get(f"/api/question-sets/{qset.pk}/export/").json()
        del data["images"][url]["credit"]
        new = self._import_new(data)
        self.assertEqual(new.credit_author, "")

    def test_non_ascii_filename_round_trip(self):
        url = self._upload("Bäume.png")
        self.assertIn("%", url)
        qset = QuestionSet.objects.create(room=self.room, title_de="Umlaut")
        Question.objects.create(
            question_set=qset, kind="single_choice",
            text_de=f'<p>x</p><img src="{url}" alt="">',
        )
        data = self.client.get(f"/api/question-sets/{qset.pk}/export/").json()
        self.assertIn(url, data["images"])
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", data, content_type="application/json"
        )
        self.assertEqual(response.json()["images_imported"], 1)
        text = QuestionSet.objects.get(pk=response.json()["id"]).questions.get().text_de
        self.assertNotIn(url, text)

    def test_invalid_entries_are_skipped_and_counted(self):
        import base64

        valid = "/media/question-images/2026/01/gut.webp"
        bad_b64 = "/media/question-images/2026/01/kaputt.webp"
        not_image = "/media/question-images/2026/01/text.webp"
        wrong_shape = "/media/question-images/2026/01/liste.webp"
        payload = {
            "format": "abstimmbar-set-v3",
            "title": "Gemischt",
            "questions": [{
                "kind": "single_choice",
                "text": "".join(
                    f'<img src="{src}" alt="">'
                    for src in (valid, bad_b64, not_image, wrong_shape)
                ),
                "options": [{"text": "A", "image": not_image}],
            }],
            "images": {
                valid: {
                    "content_type": "text/plain",  # ignored: Pillow sniffs
                    "data": base64.b64encode(self._png_bytes()).decode(),
                },
                bad_b64: {"content_type": "image/webp", "data": "!!!kein base64!!!"},
                not_image: {
                    "content_type": "image/webp",
                    "data": base64.b64encode(b"<?php echo 1; ?>").decode(),
                },
                wrong_shape: ["nope"],
                # Not referenced: never stored.
                "/media/question-images/2026/01/unbenutzt.webp": {
                    "data": base64.b64encode(self._png_bytes("red")).decode(),
                },
            },
        }
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", payload,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(response.json()["images_imported"], 1)
        self.assertEqual(response.json()["images_skipped"], 3)
        self.assertEqual(UploadedImage.objects.count(), 1)
        question = QuestionSet.objects.get(pk=response.json()["id"]).questions.get()
        self.assertNotIn(valid, question.text_de)
        self.assertIn(UploadedImage.objects.get().file.url, question.text_de)
        for kept in (bad_b64, not_image, wrong_shape):
            self.assertIn(kept, question.text_de)
        self.assertEqual(question.options.get().image, not_image)

    def test_oversize_entry_is_skipped(self):
        import base64

        src = "/media/question-images/2026/01/gross.webp"
        payload = {
            "format": "abstimmbar-set-v3",
            "title": "Gross",
            "questions": [{"kind": "single_choice", "text": f'<img src="{src}" alt="">'}],
            "images": {src: {"data": base64.b64encode(self._png_bytes()).decode()}},
        }
        with patch("rooms.transfer.MAX_IMAGE_BYTES", 10):
            response = self.client.post(
                f"/api/rooms/{self.room.pk}/import-set/", payload,
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["images_skipped"], 1)
        self.assertFalse(UploadedImage.objects.exists())

    def test_traversal_keys_are_ignored(self):
        import base64

        src = "/media/%2e%2e/%2e%2e/etc/passwd"
        payload = {
            "format": "abstimmbar-set-v3",
            "title": "Boese",
            "questions": [{
                "kind": "single_choice", "text": "<p>x</p>",
                "options": [{"text": "A", "image": src}],
            }],
            "images": {src: {"data": base64.b64encode(self._png_bytes()).decode()}},
        }
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", payload,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertFalse(UploadedImage.objects.exists())
        imported = QuestionSet.objects.get(pk=response.json()["id"])
        self.assertEqual(imported.questions.get().options.get().image, "")

    def test_empty_key_does_not_attach_to_imageless_options(self):
        import base64

        payload = {
            "format": "abstimmbar-set-v3",
            "title": "Leer",
            "questions": [{
                "kind": "single_choice", "text": "<p>x</p>",
                "options": [{"text": "A"}, {"text": "B", "image": ""}],
            }],
            "images": {"": {"data": base64.b64encode(self._png_bytes()).decode()}},
        }
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", payload,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertFalse(UploadedImage.objects.exists())
        imported = QuestionSet.objects.get(pk=response.json()["id"])
        self.assertEqual(
            list(imported.questions.get().options.values_list("image", flat=True)),
            ["", ""],
        )

    def test_long_key_imports_cleanly(self):
        import base64

        src = "/media/question-images/2026/01/" + "a" * 260 + ".webp"
        self.assertLessEqual(len(src), 300)
        payload = {
            "format": "abstimmbar-set-v3",
            "title": "Lang",
            "questions": [{"kind": "single_choice", "text": f'<img src="{src}" alt="">'}],
            "images": {src: {"data": base64.b64encode(self._png_bytes()).decode()}},
        }
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", payload,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201, response.content[:300])
        self.assertEqual(response.json()["images_imported"], 1)
        stored = UploadedImage.objects.get()
        self.assertLessEqual(len(stored.file.name), 100)

    def test_rejected_import_stores_no_images(self):
        import base64

        src = "/media/question-images/2026/01/a.webp"
        payload = {
            "format": "abstimmbar-set-v3",
            "title": "Kaputt",
            "questions": [
                {"kind": "single_choice", "text": f'<img src="{src}" alt="">'},
                {"kind": "gibt-es-nicht"},
            ],
            "images": {src: {"data": base64.b64encode(self._png_bytes()).decode()}},
        }
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", payload,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(UploadedImage.objects.exists())

    def test_v2_export_without_images_still_imports(self):
        src = "/media/question-images/2026/01/alt.webp"
        payload = {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Alt", "en": "Old"},
            "questions": [{
                "kind": "single_choice",
                "text": {"de": f'<p>x</p><img src="{src}" alt="">', "en": ""},
                "options": [{"text": {"de": "A", "en": ""}, "image": src}],
            }],
        }
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/import-set/", payload,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["images_imported"], 0)
        question = QuestionSet.objects.get(pk=response.json()["id"]).questions.get()
        self.assertIn(src, question.text_de)
        self.assertEqual(question.options.get().image, src)

    def test_import_set_without_user_keeps_references(self):
        import base64

        from .transfer import import_set

        src = "/media/question-images/2026/01/a.webp"
        imported = import_set(self.room, {
            "format": "abstimmbar-set-v3",
            "title": "Ohne Person",
            "questions": [{"kind": "single_choice", "text": f'<img src="{src}" alt="">'}],
            "images": {src: {"data": base64.b64encode(self._png_bytes()).decode()}},
        })
        self.assertIn(src, imported.questions.get().text_de)
        self.assertFalse(UploadedImage.objects.exists())


class SectionTests(ApiTestCase):
    """v2: named question groups (Abschnitte) inside a set."""

    def setUp(self):
        super().setUp()
        # Canonical (de) explicitly: used with import_set() below, which
        # requires a canonical title (#33 MR2 Task 6).
        self.qset = QuestionSet.objects.create(room=self.room, title_de="Abschnitt-Set")

    def create_section(self, title="", qset=None):
        return self.client.post(
            "/api/sections/",
            {"question_set": (qset or self.qset).pk, "title": title},
            content_type="application/json",
        )

    def test_create_blank_gets_numbered_default(self):
        first = self.create_section()
        self.assertEqual(first.status_code, 201)
        # title is a {"de","en"} map (#33 MR2); the numbered default is
        # generated for the canonical (de) language.
        self.assertEqual(first.json()["title"], {"de": "Abschnitt 1", "en": ""})
        self.assertEqual(
            self.create_section().json()["title"], {"de": "Abschnitt 2", "en": ""}
        )

    def test_positions_increment(self):
        a = self.create_section("Begrüßung").json()
        b = self.create_section("Ende").json()
        self.assertEqual((a["position"], b["position"]), (0, 1))

    def test_assign_question_to_section(self):
        section = self.create_section("Begrüßung").json()
        # Content validation (#32/#23) resolves canonical text from the
        # instance on update, so a directly-ORM-created question needs real
        # text here or this unrelated section-only PATCH would 400.
        question = Question.objects.create(
            question_set=self.qset, kind=Question.Kind.SINGLE_CHOICE, text_de="<p>Q?</p>"
        )
        response = self.client.patch(
            f"/api/questions/{question.pk}/",
            {"section": section["id"]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["section"], section["id"])

    def test_section_of_other_set_rejected(self):
        other = QuestionSet.objects.create(room=self.room, title="Anderes")
        foreign = self.create_section("X", qset=other).json()
        question = Question.objects.create(
            question_set=self.qset, kind=Question.Kind.SINGLE_CHOICE
        )
        response = self.client.patch(
            f"/api/questions/{question.pk}/",
            {"section": foreign["id"]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_deleting_section_keeps_questions_unsectioned(self):
        section = self.create_section().json()
        question = Question.objects.create(
            question_set=self.qset, kind=Question.Kind.SINGLE_CHOICE,
            section_id=section["id"],
        )
        self.assertEqual(
            self.client.delete(f"/api/sections/{section['id']}/").status_code, 204
        )
        question.refresh_from_db()
        self.assertIsNone(question.section_id)

    def test_reorder_sections_endpoint_removed(self):
        # Superseded by reorder-outline (removed before 1.0).
        response = self.client.post(
            f"/api/question-sets/{self.qset.pk}/reorder-sections/",
            {"section_ids": []},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)

    def test_non_owner_cannot_create_section(self):
        self.client.force_login(self.other)
        self.assertEqual(self.create_section("X").status_code, 400)

    def test_move_question_clears_section(self):
        section = self.create_section().json()
        target = QuestionSet.objects.create(room=self.room, title="Ziel")
        question = Question.objects.create(
            question_set=self.qset, kind=Question.Kind.SINGLE_CHOICE,
            section_id=section["id"],
        )
        response = self.client.post(
            f"/api/questions/{question.pk}/move/",
            {"question_set": target.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        question.refresh_from_db()
        self.assertEqual(question.question_set, target)
        self.assertIsNone(question.section_id)

    def test_sections_travel_with_duplicate_and_export(self):
        from rooms.models import Section
        from rooms.transfer import duplicate_set, export_set, import_set

        section = Section.objects.create(question_set=self.qset, title_de="Begrüßung")
        Question.objects.create(
            question_set=self.qset, kind=Question.Kind.SINGLE_CHOICE,
            section=section, position=0,
        )
        Question.objects.create(
            question_set=self.qset, kind=Question.Kind.WORD_CLOUD, position=1
        )

        clone = duplicate_set(self.qset, self.room)
        self.assertEqual(clone.sections.count(), 1)
        clone_q0 = clone.questions.get(position=0)
        self.assertEqual(clone_q0.section.title, "Begrüßung")
        self.assertIsNone(clone.questions.get(position=1).section)

        data = export_set(self.qset)
        # Section.title is a {"de","en"} map like every other translatable
        # field (#33 MR2 Task 6).
        self.assertEqual(
            data["sections"],
            [{"title": {"de": "Begrüßung", "en": ""}, "description": {"de": "", "en": ""}}],
        )
        self.assertEqual(data["questions"][0]["section"], 0)
        self.assertIsNone(data["questions"][1]["section"])

        imported = import_set(self.room, data)
        self.assertEqual(imported.sections.count(), 1)
        self.assertEqual(
            imported.questions.get(position=0).section.title, "Begrüßung"
        )


class SectionDescriptionTests(ApiTestCase):
    """Optional rich-text description of a section, shown on the presenter's
    interstitial slide only (translatable, sanitized like Question.text)."""

    def setUp(self):
        super().setUp()
        self.qset = QuestionSet.objects.create(room=self.room, title_de="Beschreibungs-Set")

    def test_create_with_description_map_is_sanitized(self):
        response = self.client.post(
            "/api/sections/",
            {
                "question_set": self.qset.pk,
                "title": {"de": "Teil A", "en": "Part A"},
                "description": {
                    "de": "<p>Hallo <strong>Welt</strong><script>alert(1)</script></p>",
                    "en": '<p onclick="x()">Hello</p>',
                },
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        description = response.json()["description"]
        self.assertEqual(set(description), {"de", "en"})
        self.assertIn("<strong>Welt</strong>", description["de"])
        self.assertNotIn("script", description["de"])
        self.assertNotIn("onclick", description["en"])
        from rooms.models import Section

        section = Section.objects.get(pk=response.json()["id"])
        self.assertNotIn("script", section.description_de)
        self.assertIn("Hello", section.description_en)

    def test_description_defaults_to_empty_map(self):
        response = self.client.post(
            "/api/sections/",
            {"question_set": self.qset.pk, "title": "Teil A"},
            content_type="application/json",
        )
        self.assertEqual(response.json()["description"], {"de": "", "en": ""})

    def test_update_sets_and_clears_description(self):
        from rooms.models import Section

        section = Section.objects.create(question_set=self.qset, title_de="Teil A")
        url = f"/api/sections/{section.pk}/"
        response = self.client.patch(
            url, {"description": {"de": "<p>Intro</p>", "en": ""}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["description"]["de"], "<p>Intro</p>")
        # Title untouched by a description-only PATCH.
        self.assertEqual(response.json()["title"]["de"], "Teil A")
        # A blank map clears it (unlike a title, which keeps its old value).
        response = self.client.patch(
            url, {"description": {"de": "", "en": ""}}, content_type="application/json"
        )
        self.assertEqual(response.json()["description"], {"de": "", "en": ""})
        # A PATCH without the key leaves it alone.
        self.client.patch(
            url, {"description": {"de": "<p>Wieder</p>", "en": ""}},
            content_type="application/json",
        )
        response = self.client.patch(
            url, {"title": {"de": "Teil B", "en": ""}}, content_type="application/json"
        )
        self.assertEqual(response.json()["description"]["de"], "<p>Wieder</p>")

    def test_duplicate_export_import_round_trip(self):
        from rooms.models import Section
        from rooms.transfer import duplicate_set, export_set, import_set

        Section.objects.create(
            question_set=self.qset, title_de="Teil A",
            description_de="<p>Einleitung</p>", description_en="<p>Intro</p>",
        )
        clone = duplicate_set(self.qset, self.room)
        cloned = clone.sections.get()
        self.assertEqual(
            (cloned.description_de, cloned.description_en),
            ("<p>Einleitung</p>", "<p>Intro</p>"),
        )

        data = export_set(self.qset)
        self.assertEqual(
            data["sections"][0]["description"],
            {"de": "<p>Einleitung</p>", "en": "<p>Intro</p>"},
        )
        imported = import_set(self.room, data).sections.get()
        self.assertEqual(
            (imported.description_de, imported.description_en),
            ("<p>Einleitung</p>", "<p>Intro</p>"),
        )

    def test_import_sanitizes_description_and_accepts_legacy_files(self):
        from rooms.transfer import EXPORT_FORMAT, import_set

        data = {
            "format": EXPORT_FORMAT,
            "title": {"de": "Import", "en": ""},
            "sections": [
                {
                    "title": {"de": "Teil A", "en": ""},
                    "description": {
                        "de": "<p>ok<script>alert(1)</script></p>",
                        "en": '<img src="x" onerror="alert(1)">',
                    },
                },
                {"title": "Ohne Beschreibung"},
                # v1: plain string -> canonical language.
                {"title": "Alt", "description": "<p>alt</p><iframe></iframe>"},
            ],
            "questions": [],
        }
        sections = list(import_set(self.room, data).sections.order_by("position"))
        self.assertNotIn("script", sections[0].description_de)
        self.assertIn("ok", sections[0].description_de)
        self.assertNotIn("onerror", sections[0].description_en or "")
        self.assertFalse(sections[1].description_de)
        self.assertEqual(sections[2].description_de, "<p>alt</p>")


class OutlineReorderTests(ApiTestCase):
    """Inline outline: sections and questions in one shared sequence,
    section membership derived from the nearest header above (v2 rework)."""

    def setUp(self):
        super().setUp()
        self.qset = QuestionSet.objects.create(room=self.room, title="Outline")
        from rooms.models import Section

        self.q1 = Question.objects.create(
            question_set=self.qset, kind=Question.Kind.SINGLE_CHOICE, position=0
        )
        self.q2 = Question.objects.create(
            question_set=self.qset, kind=Question.Kind.SINGLE_CHOICE, position=1
        )
        self.sec = Section.objects.create(
            question_set=self.qset, title="Teil B", position=2
        )

    def outline(self, items):
        return self.client.post(
            f"/api/question-sets/{self.qset.pk}/reorder-outline/",
            {"items": items},
            content_type="application/json",
        )

    def test_membership_follows_position(self):
        # Order: q1, [Teil B], q2  → q1 unsectioned, q2 in Teil B.
        response = self.outline([
            {"type": "question", "id": self.q1.pk},
            {"type": "section", "id": self.sec.pk},
            {"type": "question", "id": self.q2.pk},
        ])
        self.assertEqual(response.status_code, 200)
        self.q1.refresh_from_db()
        self.q2.refresh_from_db()
        self.sec.refresh_from_db()
        self.assertIsNone(self.q1.section_id)
        self.assertEqual(self.q2.section_id, self.sec.pk)
        # Positions form the shared sequence in listed order.
        self.assertEqual(
            (self.q1.position, self.sec.position, self.q2.position), (0, 1, 2)
        )

    def test_dragging_question_above_header_unsections_it(self):
        # Start: [Teil B], q1, q2  → both in Teil B.
        self.outline([
            {"type": "section", "id": self.sec.pk},
            {"type": "question", "id": self.q1.pk},
            {"type": "question", "id": self.q2.pk},
        ])
        self.q1.refresh_from_db()
        self.assertEqual(self.q1.section_id, self.sec.pk)
        # Move q1 above the header → unsectioned.
        self.outline([
            {"type": "question", "id": self.q1.pk},
            {"type": "section", "id": self.sec.pk},
            {"type": "question", "id": self.q2.pk},
        ])
        self.q1.refresh_from_db()
        self.assertIsNone(self.q1.section_id)

    def test_incomplete_outline_rejected(self):
        response = self.outline([{"type": "question", "id": self.q1.pk}])
        self.assertEqual(response.status_code, 400)

    def test_new_question_inherits_last_section(self):
        # After placing q2 in the section, a freshly created question joins it.
        self.outline([
            {"type": "question", "id": self.q1.pk},
            {"type": "section", "id": self.sec.pk},
            {"type": "question", "id": self.q2.pk},
        ])
        response = self.client.post(
            "/api/questions/",
            {"question_set": self.qset.pk, "kind": "single_choice"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["section"], self.sec.pk)


class AiGenerateDraftTests(TestCase):
    """Validation of model output into draft questions (Paket 5)."""

    def test_validates_and_repairs_answer_key(self):
        from .ai_generate import ALLOWED_KINDS, build_drafts

        data = {"questions": [
            {"kind": "single_choice", "text": "Q1", "options": [
                {"text": "A", "is_correct": False},
                {"text": "B", "is_correct": True},
                {"text": "C"}]},
            {"kind": "single_choice", "text": "Qm", "options": [
                {"text": "a", "is_correct": True},
                {"text": "b", "is_correct": True}]},  # two correct → forced to one
            {"kind": "multiple_choice", "text": "Q2", "options": [
                {"text": "X"}, {"text": "Y"}]},  # none correct → first forced
            {"kind": "single_choice", "text": "Q3", "options": [{"text": "only"}]},  # <2 → drop
            {"kind": "open_text", "text": "Q4", "options": [{"text": "ignored"}]},
            {"kind": "foo", "text": "Q5"},  # unknown kind → drop
            {"kind": "single_choice", "text": "", "options": [
                {"text": "a"}, {"text": "b"}]},  # empty text → drop
        ]}
        drafts = build_drafts(data, ALLOWED_KINDS, count=10)
        self.assertEqual(
            [(d["kind"], d["text"]) for d in drafts],
            [("single_choice", "Q1"), ("single_choice", "Qm"),
             ("multiple_choice", "Q2"), ("open_text", "Q4")],
        )
        self.assertEqual([o["is_correct"] for o in drafts[0]["options"]], [False, True, False])
        self.assertEqual([o["is_correct"] for o in drafts[1]["options"]], [True, False])
        self.assertTrue(drafts[2]["options"][0]["is_correct"])
        self.assertEqual(drafts[3]["options"], [])

    def test_respects_count_and_kind_filter(self):
        from .ai_generate import build_drafts

        data = {"questions": [{"kind": "open_text", "text": f"Q{i}"} for i in range(10)]}
        self.assertEqual(len(build_drafts(data, ["open_text"], count=3)), 3)
        # a single_choice draft is dropped when only open_text is allowed
        data2 = {"questions": [
            {"kind": "single_choice", "text": "S", "options": [
                {"text": "a", "is_correct": True}, {"text": "b"}]},
            {"kind": "open_text", "text": "O"},
        ]}
        self.assertEqual(
            [d["kind"] for d in build_drafts(data2, ["open_text"], count=10)],
            ["open_text"],
        )

    def test_open_text_draft_carries_model_solution(self):
        from .ai_generate import build_drafts

        data = {"questions": [
            {"kind": "open_text", "text": "Was ist Photosynthese?",
             "model_solution": "  Umwandlung von Licht in chemische Energie.  "},
            {"kind": "open_text", "text": "Nenne ein Beispiel."},
        ]}
        drafts = build_drafts(data, ["open_text"], 5)
        self.assertEqual(drafts[0]["model_solution"], "Umwandlung von Licht in chemische Energie.")
        self.assertEqual(drafts[1]["model_solution"], "")


class AiGenerateEndpointTests(ApiTestCase):
    """The set-level ai-generate action (chat_json + extraction mocked)."""

    def setUp(self):
        super().setUp()
        from unittest import mock

        from django.test import override_settings
        self.mock = mock
        self.override_settings = override_settings
        self.qs = QuestionSet.objects.create(room=self.room, title="T")
        self.url = f"/api/question-sets/{self.qs.pk}/ai-generate/"

    def test_disabled_returns_503(self):
        with self.override_settings(
            AI_PROVIDER="none", AI_BASE_URL="", AI_API_KEY="", AI_MODEL=""
        ):
            r = self.client.post(self.url, {"text": "Material"})
        self.assertEqual(r.status_code, 503)

    def test_generates_from_pasted_text(self):
        from .models import GenerationJob
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.generation.start_job"
        ) as start:
            r = self.client.post(
                self.url,
                {"text": "Ein längerer Materialtext.", "kinds": "open_text"},
            )
        self.assertEqual(r.status_code, 201)
        job = GenerationJob.objects.get(pk=r.json()["job_id"])
        self.assertEqual(job.source_text, "Ein längerer Materialtext.")
        self.assertEqual(job.kinds, ["open_text"])
        start.assert_called_once()

    def test_guidance_is_stored_on_the_job(self):
        from .models import GenerationJob
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.generation.start_job"
        ):
            r = self.client.post(
                self.url,
                {"text": "Ein längerer Materialtext.", "guidance": "Nur Alltagsbeispiele"},
            )
        job = GenerationJob.objects.get(pk=r.json()["job_id"])
        self.assertEqual(job.guidance, "Nur Alltagsbeispiele")

    def test_no_text_returns_400(self):
        with self.override_settings(**AI_ON):
            r = self.client.post(self.url, {})
        self.assertEqual(r.status_code, 400)

    def test_requires_owner(self):
        self.client.force_login(self.other)  # not an owner of the room
        with self.override_settings(**AI_ON):
            r = self.client.post(self.url, {"text": "x"})
        self.assertEqual(r.status_code, 404)

    def test_unsupported_file_returns_400_without_model_call(self):
        import io

        upload = io.BytesIO(b"plain notes")
        upload.name = "notes.txt"
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.generation.start_job"
        ) as start:
            r = self.client.post(self.url, {"file": upload})
        self.assertEqual(r.status_code, 400)
        start.assert_not_called()

    def test_level_is_stored_on_the_job(self):
        from .models import GenerationJob
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.generation.start_job"
        ):
            r = self.client.post(
                self.url,
                {"text": "asdfghjkl", "kinds": "single_choice", "level": "deep"},
            )
        job = GenerationJob.objects.get(pk=r.json()["job_id"])
        self.assertEqual(job.level, "deep")

    def test_unknown_level_falls_back_to_mixed(self):
        from .models import GenerationJob
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.generation.start_job"
        ):
            r = self.client.post(
                self.url,
                {"text": "x", "kinds": "single_choice", "level": "bogus"},
            )
        job = GenerationJob.objects.get(pk=r.json()["job_id"])
        self.assertEqual(job.level, "mixed")


class GenerationEndpointTests(ApiTestCase):
    """Job create / status / active / cancel actions (worker itself mocked out)."""

    def setUp(self):
        super().setUp()
        from unittest import mock

        from django.test import override_settings
        self.mock, self.override_settings = mock, override_settings
        self.qs = QuestionSet.objects.create(room=self.room, title="T")
        self.url = f"/api/question-sets/{self.qs.pk}/ai-generate/"

    def test_payload_carries_source_and_skipped(self):
        from .models import GenerationJob
        skipped = [{"reason": "invalid", "detail": "Zeile 3", "count": 1}]
        GenerationJob.objects.create(
            question_set=self.qs, created_by=self.owner, source_text="x",
            source="import", skipped=skipped,
        )
        with self.override_settings(**AI_ON):
            r = self.client.get(f"/api/question-sets/{self.qs.pk}/ai-generate/active/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["source"], "import")
        self.assertEqual(r.json()["skipped"], skipped)

    def test_payload_format_empty_for_ai_job(self):
        from .models import GenerationJob
        GenerationJob.objects.create(
            question_set=self.qs, created_by=self.owner, source_text="x",
        )
        with self.override_settings(**AI_ON):
            r = self.client.get(f"/api/question-sets/{self.qs.pk}/ai-generate/active/")
        self.assertEqual(r.json()["source"], "ai")
        self.assertEqual(r.json()["format"], "")

    def test_post_creates_job_and_returns_id(self):
        from .models import GenerationJob
        with self.override_settings(**AI_ON), \
             self.mock.patch("rooms.views.generation.start_job") as start:
            r = self.client.post(self.url, {"text": "Ein Materialtext.", "kinds": "open_text"})
        self.assertEqual(r.status_code, 201)
        job = GenerationJob.objects.get(pk=r.json()["job_id"])
        self.assertEqual(job.source_text, "Ein Materialtext.")
        start.assert_called_once()

    def test_new_job_cancels_previous_active(self):
        from .models import GenerationJob
        old = GenerationJob.objects.create(
            question_set=self.qs, created_by=self.owner, source_text="x",
            status=GenerationJob.Status.RUNNING,
        )
        with self.override_settings(**AI_ON), self.mock.patch("rooms.views.generation.start_job"):
            self.client.post(self.url, {"text": "neu"})
        old.refresh_from_db()
        self.assertEqual(old.status, GenerationJob.Status.CANCELLED)

    def test_status_and_active_and_cancel(self):
        from .models import GenerationJob
        job = GenerationJob.objects.create(
            question_set=self.qs, created_by=self.owner, source_text="x",
            total_chunks=4, done_chunks=1, drafts=[{"kind": "open_text", "text": "F"}],
            status=GenerationJob.Status.RUNNING,
        )
        with self.override_settings(**AI_ON):
            s = self.client.get(f"{self.url}jobs/{job.pk}/")
            a = self.client.get(f"{self.url}active/")
            c = self.client.post(f"{self.url}jobs/{job.pk}/cancel/")
        self.assertEqual(s.json()["done_chunks"], 1)
        self.assertEqual(a.json()["id"], job.pk)
        self.assertEqual(c.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, GenerationJob.Status.CANCELLED)

    def _done_job(self, texts):
        from .models import GenerationJob
        return GenerationJob.objects.create(
            question_set=self.qs, created_by=self.owner, source_text="x",
            status=GenerationJob.Status.DONE,
            drafts=[{"kind": "open_text", "text": t, "options": []} for t in texts],
        )

    def test_imported_keeps_unselected_proposals(self):
        # #292: taking over some proposals keeps the others for later.
        job = self._done_job(["A", "B", "C"])
        with self.override_settings(**AI_ON):
            r = self.client.post(
                f"{self.url}jobs/{job.pk}/imported/", {"texts": ["A", "C"]},
                content_type="application/json",
            )
            # Repeating the request is harmless (texts, not indices).
            again = self.client.post(
                f"{self.url}jobs/{job.pk}/imported/", {"texts": ["A", "C"]},
                content_type="application/json",
            )
            active = self.client.get(f"{self.url}active/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual([d["text"] for d in r.json()["drafts"]], ["B"])
        self.assertEqual(r.json()["imported_count"], 2)
        self.assertFalse(r.json()["reviewed"])
        self.assertEqual(again.json()["imported_count"], 2)
        self.assertEqual(active.json()["id"], job.pk)  # still offered for review
        job.refresh_from_db()
        self.assertFalse(job.reviewed)

    def test_importing_the_last_proposals_marks_reviewed(self):
        job = self._done_job(["A", "B"])
        with self.override_settings(**AI_ON):
            r = self.client.post(
                f"{self.url}jobs/{job.pk}/imported/", {"texts": ["A", "B"]},
                content_type="application/json",
            )
            active = self.client.get(f"{self.url}active/")
        self.assertTrue(r.json()["reviewed"])
        self.assertEqual(r.json()["drafts"], [])
        self.assertEqual(active.json(), {})

    def test_discarding_the_rest_marks_reviewed(self):
        job = self._done_job(["A", "B"])
        with self.override_settings(**AI_ON):
            self.client.post(
                f"{self.url}jobs/{job.pk}/imported/", {"texts": ["A"]},
                content_type="application/json",
            )
            self.client.post(f"{self.url}jobs/{job.pk}/reviewed/")
        job.refresh_from_db()
        self.assertTrue(job.reviewed)

    def test_imported_rejects_running_job_and_bad_body(self):
        from .models import GenerationJob
        job = self._done_job(["A"])
        GenerationJob.objects.filter(pk=job.pk).update(status=GenerationJob.Status.RUNNING)
        with self.override_settings(**AI_ON):
            running = self.client.post(
                f"{self.url}jobs/{job.pk}/imported/", {"texts": ["A"]},
                content_type="application/json",
            )
            bad = self.client.post(
                f"{self.url}jobs/{job.pk}/imported/", {"texts": "A"},
                content_type="application/json",
            )
        self.assertEqual(running.status_code, 400)
        self.assertEqual(bad.status_code, 400)
        job.refresh_from_db()
        self.assertEqual(len(job.drafts), 1)

    def test_imported_foreign_job_returns_404(self):
        from .models import GenerationJob
        other_qs = QuestionSet.objects.create(room=self.room, title="Other")
        job = GenerationJob.objects.create(
            question_set=other_qs, created_by=self.owner, source_text="x",
            status=GenerationJob.Status.DONE, drafts=[{"text": "A"}],
        )
        with self.override_settings(**AI_ON):
            r = self.client.post(
                f"{self.url}jobs/{job.pk}/imported/", {"texts": ["A"]},
                content_type="application/json",
            )
        self.assertEqual(r.status_code, 404)

    def test_new_job_does_not_touch_other_sets_running_job(self):
        from .models import GenerationJob
        other_qs = QuestionSet.objects.create(room=self.room, title="Other")
        other = GenerationJob.objects.create(
            question_set=other_qs, created_by=self.owner, source_text="x",
            status=GenerationJob.Status.RUNNING,
        )
        with self.override_settings(**AI_ON), self.mock.patch("rooms.views.generation.start_job"):
            self.client.post(self.url, {"text": "neu"})
        other.refresh_from_db()
        self.assertEqual(other.status, GenerationJob.Status.RUNNING)  # untouched

    def test_cancel_foreign_job_returns_404(self):
        from .models import GenerationJob
        other_qs = QuestionSet.objects.create(room=self.room, title="Other")
        job = GenerationJob.objects.create(
            question_set=other_qs, created_by=self.owner, source_text="x")
        with self.override_settings(**AI_ON):
            r = self.client.post(f"{self.url}jobs/{job.pk}/cancel/")
        self.assertEqual(r.status_code, 404)

    def test_start_computes_target_from_density(self):
        from .models import GenerationJob
        with self.override_settings(**AI_ON), self.mock.patch("rooms.views.generation.start_job"):
            r = self.client.post(self.url, {"text": "w " * 4000, "density": "0.5"})
        self.assertEqual(r.status_code, 201)
        job = GenerationJob.objects.get(pk=r.json()["job_id"])
        self.assertEqual(job.density, 0.5)
        self.assertGreaterEqual(job.pages, 1)
        self.assertEqual(job.target_count, max(1, round(0.5 * job.pages)))

    def test_start_stores_focus_within_kinds_and_drops_if_all(self):
        from .models import GenerationJob
        with self.override_settings(**AI_ON), self.mock.patch("rooms.views.generation.start_job"):
            r = self.client.post(self.url, {
                "text": "Stoff", "kinds": "single_choice,multiple_choice,open_text",
                "focus": "single_choice,open_text,likert",  # likert not a kind → dropped
            })
        job = GenerationJob.objects.get(pk=r.json()["job_id"])
        self.assertEqual(sorted(job.focus_kinds), ["open_text", "single_choice"])
        # Focus covering all selected kinds is dropped (no priority).
        with self.override_settings(**AI_ON), self.mock.patch("rooms.views.generation.start_job"):
            r2 = self.client.post(self.url, {
                "text": "Stoff", "kinds": "single_choice,open_text",
                "focus": "single_choice,open_text",
            })
        job2 = GenerationJob.objects.get(pk=r2.json()["job_id"])
        self.assertEqual(job2.focus_kinds, [])

    def test_active_generation_is_user_scoped_and_prioritises_running(self):
        from .models import GenerationJob
        other_qs = QuestionSet.objects.create(room=self.room, title="Other")
        GenerationJob.objects.create(
            question_set=other_qs, created_by=self.owner, source_text="x",
            status=GenerationJob.Status.DONE,
        )
        running = GenerationJob.objects.create(
            question_set=self.qs, created_by=self.owner, source_text="x",
            status=GenerationJob.Status.RUNNING,
        )
        stranger = User.objects.create_user(username="zoe")
        GenerationJob.objects.create(
            question_set=self.qs, created_by=stranger, source_text="x",
            status=GenerationJob.Status.RUNNING,
        )
        with self.override_settings(**AI_ON):
            r = self.client.get("/api/question-sets/active-generation/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["id"], running.id)  # running > done, only mine
        self.assertIn("set_title", r.json())

    def test_reviewed_endpoint_sets_flag_and_404s_foreign(self):
        from .models import GenerationJob
        job = GenerationJob.objects.create(
            question_set=self.qs, created_by=self.owner, source_text="x",
            status=GenerationJob.Status.DONE,
        )
        with self.override_settings(**AI_ON):
            ok = self.client.post(f"{self.url}jobs/{job.pk}/reviewed/")
        self.assertEqual(ok.status_code, 200)
        job.refresh_from_db()
        self.assertTrue(job.reviewed)
        other_qs = QuestionSet.objects.create(room=self.room, title="Other")
        foreign = GenerationJob.objects.create(
            question_set=other_qs, created_by=self.owner, source_text="x")
        with self.override_settings(**AI_ON):
            r = self.client.post(f"{self.url}jobs/{foreign.pk}/reviewed/")
        self.assertEqual(r.status_code, 404)

    def _finished_job(self, **kwargs):
        from .models import GenerationJob
        fields = {
            "question_set": self.qs, "created_by": self.owner, "source_text": "Stoff " * 10,
            "source_chars": 60, "kinds": ["open_text"], "focus_kinds": [], "level": "deep",
            "guidance": "Bitte konkret", "pages": 3, "density": 2.0, "target_count": 6,
            "status": GenerationJob.Status.FAILED, "error": "Fehler",
        }
        fields.update(kwargs)
        return GenerationJob.objects.create(**fields)

    def test_retry_clones_failed_job_and_starts_it(self):
        from .models import GenerationJob
        old = self._finished_job()
        with self.override_settings(**AI_ON), \
             self.mock.patch("rooms.views.generation.start_job") as start:
            r = self.client.post(f"{self.url}jobs/{old.pk}/retry/")
        self.assertEqual(r.status_code, 201)
        new = GenerationJob.objects.get(pk=r.json()["job_id"])
        self.assertNotEqual(new.pk, old.pk)
        start.assert_called_once_with(new)
        self.assertEqual(new.status, GenerationJob.Status.PENDING)
        for field in ("source_text", "source_chars", "kinds", "focus_kinds", "level",
                      "guidance", "pages", "density", "target_count"):
            self.assertEqual(getattr(new, field), getattr(old, field), field)
        self.assertEqual(new.created_by, self.owner)
        old.refresh_from_db()
        self.assertTrue(old.reviewed)
        with self.override_settings(**AI_ON):
            active = self.client.get(f"{self.url}active/").json()
        self.assertEqual(active["id"], new.pk)

    def test_retry_accepts_empty_done_but_not_jobs_with_drafts_or_running(self):
        from .models import GenerationJob
        empty = self._finished_job(status=GenerationJob.Status.DONE, error="")
        with_drafts = self._finished_job(
            status=GenerationJob.Status.DONE, drafts=[{"kind": "open_text", "text": "F"}])
        running = self._finished_job(status=GenerationJob.Status.RUNNING)
        with self.override_settings(**AI_ON), \
             self.mock.patch("rooms.views.generation.start_job"):
            # (a successful retry cancels the set's running job, so check it first)
            self.assertEqual(
                self.client.post(f"{self.url}jobs/{running.pk}/retry/").status_code, 400)
            self.assertEqual(
                self.client.post(f"{self.url}jobs/{with_drafts.pk}/retry/").status_code, 400)
            self.assertEqual(
                self.client.post(f"{self.url}jobs/{empty.pk}/retry/").status_code, 201)

    def test_retry_foreign_job_404_and_disabled_503(self):
        other_qs = QuestionSet.objects.create(room=self.room, title="Other")
        foreign = self._finished_job(question_set=other_qs)
        mine = self._finished_job()
        with self.override_settings(**AI_ON), \
             self.mock.patch("rooms.views.generation.start_job") as start:
            r = self.client.post(f"{self.url}jobs/{foreign.pk}/retry/")
        self.assertEqual(r.status_code, 404)
        with self.override_settings(
            AI_PROVIDER="none", AI_BASE_URL="", AI_API_KEY="", AI_MODEL=""
        ), self.mock.patch("rooms.views.generation.start_job") as start:
            r = self.client.post(f"{self.url}jobs/{mine.pk}/retry/")
        self.assertEqual(r.status_code, 503)
        start.assert_not_called()

    def test_new_generation_dismisses_older_unreviewed_jobs(self):
        # #303: an old finished run with pending proposals must not resurface
        # once the new run is reviewed/discarded.
        from .models import GenerationJob
        old_done = self._finished_job(
            status=GenerationJob.Status.DONE, drafts=[{"kind": "open_text", "text": "Alt"}])
        old_failed = self._finished_job()
        other_qs = QuestionSet.objects.create(room=self.room, title="Other")
        elsewhere = self._finished_job(question_set=other_qs, status=GenerationJob.Status.DONE)
        with self.override_settings(**AI_ON), \
             self.mock.patch("rooms.views.generation.start_job"):
            r = self.client.post(self.url, {"text": "Neues Material"})
        self.assertEqual(r.status_code, 201)
        new = GenerationJob.objects.get(pk=r.json()["job_id"])
        self.assertFalse(new.reviewed)
        for job in (old_done, old_failed):
            job.refresh_from_db()
            self.assertTrue(job.reviewed)
        elsewhere.refresh_from_db()
        self.assertFalse(elsewhere.reviewed)  # other sets untouched
        # The new run is dismissed → the old proposals do not come back.
        with self.override_settings(**AI_ON):
            self.client.post(f"{self.url}jobs/{new.pk}/reviewed/")
            self.assertEqual(self.client.get(f"{self.url}active/").json(), {})

    def test_invalid_start_keeps_older_proposals(self):
        from .models import GenerationJob
        old_done = self._finished_job(
            status=GenerationJob.Status.DONE, drafts=[{"kind": "open_text", "text": "Alt"}])
        with self.override_settings(**AI_ON), \
             self.mock.patch("rooms.views.generation.start_job"):
            r = self.client.post(self.url, {"text": ""})
        self.assertEqual(r.status_code, 400)
        old_done.refresh_from_db()
        self.assertFalse(old_done.reviewed)

    def test_set_active_returns_only_unreviewed(self):
        from .models import GenerationJob
        GenerationJob.objects.create(
            question_set=self.qs, created_by=self.owner, source_text="x",
            status=GenerationJob.Status.DONE, reviewed=True,
        )
        with self.override_settings(**AI_ON):
            r = self.client.get(f"{self.url}active/")
        self.assertEqual(r.json(), {})  # reviewed job is not surfaced


class OwnershipTests(ApiTestCase):
    """Besitzer, transfer and leave for shared rooms (#25/#26)."""

    def setUp(self):
        super().setUp()
        self.room.owner = self.owner
        self.room.save(update_fields=["owner"])

    def test_serializer_exposes_ownership(self):
        self.room.owners.add(self.other)
        data = self.client.get(f"/api/rooms/{self.room.pk}/").json()
        self.assertTrue(data["is_owner"])
        self.assertEqual(data["owner_count"], 2)
        self.assertEqual(data["owner_name"], "frank")
        # From the co-owner's perspective the room is shared with them.
        self.client.force_login(self.other)
        data = self.client.get(f"/api/rooms/{self.room.pk}/").json()
        self.assertFalse(data["is_owner"])

    def test_transfer_owner(self):
        self.room.owners.add(self.other)
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/transfer-owner/", {"user": self.other.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.room.refresh_from_db()
        self.assertEqual(self.room.owner, self.other)
        flags = {o["username"]: o["is_owner"] for o in response.json()["owners"]}
        self.assertEqual(flags, {"frank": False, "eve": True})

    def test_transfer_target_must_be_co_owner(self):
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/transfer-owner/", {"user": self.other.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_only_owner_can_transfer(self):
        self.room.owners.add(self.other)
        self.client.force_login(self.other)
        response = self.client.post(
            f"/api/rooms/{self.room.pk}/transfer-owner/", {"user": self.other.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_co_owner_can_leave(self):
        self.room.owners.add(self.other)
        self.client.force_login(self.other)
        response = self.client.post(f"/api/rooms/{self.room.pk}/leave/")
        self.assertEqual(response.status_code, 204)
        self.assertNotIn(self.other, self.room.owners.all())

    def test_owner_cannot_leave_without_transfer(self):
        self.room.owners.add(self.other)
        response = self.client.post(f"/api/rooms/{self.room.pk}/leave/")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()["detail"],
            "As the owner you cannot leave — transfer the room first or delete it.",
        )
        self.assertIn(self.owner, self.room.owners.all())

    def test_besitzer_cannot_be_removed_before_transfer(self):
        self.room.owners.add(self.other)
        response = self.client.delete(
            f"/api/rooms/{self.room.pk}/owners/{self.owner.pk}/"
        )
        self.assertEqual(response.status_code, 409)

    def test_only_owner_can_delete_room(self):
        self.room.owners.add(self.other)
        self.client.force_login(self.other)
        response = self.client.delete(f"/api/rooms/{self.room.pk}/")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json()["detail"],
            "Only the owner can delete the room. You can leave the sharing instead.",
        )
        self.assertTrue(Room.objects.filter(pk=self.room.pk).exists())
        # The Besitzer may delete for everyone.
        self.client.force_login(self.owner)
        response = self.client.delete(f"/api/rooms/{self.room.pk}/")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Room.objects.filter(pk=self.room.pk).exists())

    def test_create_sets_owner(self):
        response = self.client.post(
            "/api/rooms/", {"title": "Neu"}, content_type="application/json"
        )
        room = Room.objects.get(pk=response.json()["id"])
        self.assertEqual(room.owner, self.owner)


class RoomVisibilityTests(TestCase):
    """The overview is personal for everyone; staff opts into the full list
    with ?all=1 (is_owner no longer implies staff, and is_member reflects
    shared/co-owned rooms)."""

    def setUp(self):
        self.owner = User.objects.create_user(username="owner")
        self.other = User.objects.create_user(username="other")
        self.staff = User.objects.create_user(username="chef", is_staff=True)
        # A room owned by `owner`, with `other` as co-owner (member, not owner).
        with translation.override("de"):
            self.room = Room.objects.create(title="R", owner=self.owner)
        self.room.owners.add(self.owner, self.other)
        # A room fully foreign to `staff` (and to `other`).
        with translation.override("de"):
            self.foreign = Room.objects.create(title="F", owner=self.owner)
        self.foreign.owners.add(self.owner)

    def test_is_owner_false_for_staff_on_foreign_room(self):
        self.client.force_login(self.staff)
        # Staff is not a member of `foreign`, so the room is only reachable
        # via the ?all=1 opt-in — is_owner must still be false there (staff
        # privilege no longer implies ownership).
        r = self.client.get(f"/api/rooms/{self.foreign.pk}/?all=1")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["is_owner"])

    def test_is_owner_true_for_actual_owner(self):
        self.client.force_login(self.owner)
        r = self.client.get(f"/api/rooms/{self.room.pk}/")
        self.assertTrue(r.json()["is_owner"])

    def test_is_member_reflects_membership(self):
        self.client.force_login(self.other)
        r = self.client.get(f"/api/rooms/{self.room.pk}/")
        body = r.json()
        self.assertTrue(body["is_member"])
        self.assertFalse(body["is_owner"])  # co-owner, not the owner

    def test_is_member_false_for_non_member(self):
        # `staff` can see `foreign` via ?all=1 but is not one of its owners.
        self.client.force_login(self.staff)
        r = self.client.get(f"/api/rooms/{self.foreign.pk}/?all=1")
        self.assertFalse(r.json()["is_member"])

    def test_list_default_hides_foreign_rooms_even_for_staff(self):
        self.client.force_login(self.staff)
        r = self.client.get("/api/rooms/?page_size=1000")
        ids = {row["id"] for row in r.json()["results"]}
        self.assertNotIn(self.room.pk, ids)     # staff is not a member
        self.assertNotIn(self.foreign.pk, ids)

    def test_list_all_returns_everything_for_staff(self):
        self.client.force_login(self.staff)
        r = self.client.get("/api/rooms/?page_size=1000&all=1")
        ids = {row["id"] for row in r.json()["results"]}
        self.assertIn(self.room.pk, ids)
        self.assertIn(self.foreign.pk, ids)

    def test_all_param_ignored_for_non_staff(self):
        self.client.force_login(self.other)  # member of self.room only
        r = self.client.get("/api/rooms/?page_size=1000&all=1")
        ids = {row["id"] for row in r.json()["results"]}
        self.assertIn(self.room.pk, ids)
        self.assertNotIn(self.foreign.pk, ids)

    def test_staff_can_retrieve_foreign_room_detail_without_all_param(self):
        # Regression guard: get_object() (retrieve/update/destroy) must reach
        # every room for staff even without ?all=1 — only LIST is personal.
        self.client.force_login(self.staff)
        r = self.client.get(f"/api/rooms/{self.foreign.pk}/")
        self.assertEqual(r.status_code, 200)

    def test_non_staff_cannot_retrieve_foreign_room_detail(self):
        # Non-owner, non-staff must never reach a foreign room's detail.
        self.client.force_login(self.other)  # member of self.room, not foreign
        r = self.client.get(f"/api/rooms/{self.foreign.pk}/")
        self.assertEqual(r.status_code, 404)

    def test_owner_not_in_members_still_listed_by_default(self):
        # Legacy data (migration 0018_room_owner): owner FK set without
        # guaranteed owners M2M membership. Must still show up by default.
        u = User.objects.create_user(username="legacy_owner")
        with translation.override("de"):
            room = Room.objects.create(title="Legacy", owner=u)
        # Deliberately NOT room.owners.add(u).
        self.client.force_login(u)
        r = self.client.get("/api/rooms/?page_size=1000")
        self.assertEqual(r.status_code, 200)
        rows = {row["id"]: row for row in r.json()["results"]}
        self.assertIn(room.pk, rows)
        self.assertTrue(rows[room.pk]["is_owner"])

        detail = self.client.get(f"/api/rooms/{room.pk}/")
        self.assertEqual(detail.status_code, 200)

    def test_owned_room_category_stable_across_all_toggle(self):
        # A staff-owned room without owners M2M membership must appear in
        # both the default and the ?all=1 list as is_owner=True — it must
        # not "jump" into view only when toggling show-all.
        with translation.override("de"):
            room = Room.objects.create(title="StaffOwned", owner=self.staff)
        # Deliberately NOT room.owners.add(self.staff).
        self.client.force_login(self.staff)

        default = self.client.get("/api/rooms/?page_size=1000")
        default_rows = {row["id"]: row for row in default.json()["results"]}
        self.assertIn(room.pk, default_rows)
        self.assertTrue(default_rows[room.pk]["is_owner"])

        all_rooms = self.client.get("/api/rooms/?page_size=1000&all=1")
        all_rows = {row["id"]: row for row in all_rooms.json()["results"]}
        self.assertIn(room.pk, all_rows)
        self.assertTrue(all_rows[room.pk]["is_owner"])

    def test_ensure_owner_membership_adds_missing_owner(self):
        from rooms.migrations._owner_membership import ensure_owner_membership
        u = User.objects.create_user(username="lonelyowner")
        with translation.override("de"):
            r = Room.objects.create(title="legacy", owner=u)  # NOT added to owners
        self.assertFalse(r.owners.filter(pk=u.pk).exists())
        fixed = ensure_owner_membership(Room)
        self.assertGreaterEqual(fixed, 1)
        self.assertTrue(r.owners.filter(pk=u.pk).exists())
        # idempotent: this room is already fixed, so a second run counts it 0
        self.assertEqual(ensure_owner_membership(Room), 0)
        self.assertTrue(r.owners.filter(pk=u.pk).exists())


class ModeltranslationTests(TestCase):
    # Note: Django's LANGUAGE_CODE (UI default) is "en", while
    # MODELTRANSLATION_DEFAULT_LANGUAGE (content canonical) is "de" — these are
    # deliberately distinct (#33 MR1 vs MR2). Outside a request/override,
    # translation.get_language() returns LANGUAGE_CODE, not the content
    # default, so writing the "canonical" value needs an explicit override
    # here (a real request would have LocaleMiddleware set the active
    # language instead).
    def test_bare_field_follows_active_language_with_fallback(self):
        with translation.override("de"):
            room = Room.objects.create(title="Bio 101")  # canonical (de)
        room.title_en = "Biology 101"
        room.save()
        with translation.override("en"):
            self.assertEqual(Room.objects.get(pk=room.pk).title, "Biology 101")
        with translation.override("de"):
            self.assertEqual(Room.objects.get(pk=room.pk).title, "Bio 101")

    def test_missing_translation_falls_back_to_default(self):
        with translation.override("de"):
            room = Room.objects.create(title="Nur Deutsch")
        with translation.override("en"):
            self.assertEqual(Room.objects.get(pk=room.pk).title, "Nur Deutsch")


class TranslatedMapContractTests(ApiTestCase):
    """The {de,en}-map contract (TranslatedMapMixin) wired into the rooms
    serializers (#33 MR2 Task 2)."""

    def test_read_returns_language_map(self):
        # self.room's canonical (de) value was set in ApiTestCase.setUp.
        response = self.client.get(f"/api/rooms/{self.room.pk}/").json()
        self.assertEqual(response["title"], {"de": "Bio 101", "en": ""})

    def test_write_with_map_sets_both_columns(self):
        response = self.client.patch(
            f"/api/rooms/{self.room.pk}/",
            {"title": {"de": "Biologie", "en": "Biology"}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["title"], {"de": "Biologie", "en": "Biology"})
        self.room.refresh_from_db()
        self.assertEqual(self.room.title_de, "Biologie")
        self.assertEqual(self.room.title_en, "Biology")

    def test_empty_second_language_stores_none(self):
        response = self.client.patch(
            f"/api/rooms/{self.room.pk}/",
            {"title": {"de": "Biologie", "en": ""}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.room.refresh_from_db()
        self.assertEqual(self.room.title_de, "Biologie")
        self.assertIsNone(self.room.title_en)

    def test_legacy_plain_string_write_still_works(self):
        # Other apps' tests (and older clients) send {"title": "X"} — must
        # keep working, writing the canonical (de) language only.
        response = self.client.post(
            "/api/rooms/", {"title": "Legacy Title"}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 201)
        room = Room.objects.get(pk=response.json()["id"])
        self.assertEqual(room.title_de, "Legacy Title")
        self.assertIsNone(room.title_en)

    def test_overlong_value_returns_400(self):
        # The base field (and its max_length validator) is popped out before
        # DRF's own validation runs, so the mixin must enforce it itself —
        # an over-long value must come back as a clean 400 (like the plain
        # CharField used to give), not silently truncate to max_length or
        # fail at the DB.
        response = self.client.post(
            "/api/rooms/",
            {"title": {"de": "x" * 250, "en": ""}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("title", response.json())
        self.assertFalse(Room.objects.filter(title_de__startswith="xxx").exists())

        # Same check on update, over the field's exact boundary (+1).
        response = self.client.patch(
            f"/api/rooms/{self.room.pk}/",
            {"title": {"de": "y" * 201, "en": ""}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.room.refresh_from_db()
        self.assertEqual(self.room.title_de, "Bio 101")  # unchanged

    def test_blank_full_map_update_is_noop(self):
        # Pre-map contract: a blank value on update means "keep the old
        # value" — for every language, not just the canonical one.
        self.client.patch(
            f"/api/rooms/{self.room.pk}/",
            {"title": {"de": "Biologie", "en": "Biology"}},
            content_type="application/json",
        )
        response = self.client.patch(
            f"/api/rooms/{self.room.pk}/",
            {"title": {"de": "", "en": ""}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["title"], {"de": "Biologie", "en": "Biology"})
        self.room.refresh_from_db()
        self.assertEqual(self.room.title_de, "Biologie")
        self.assertEqual(self.room.title_en, "Biology")

    def test_blank_secondary_language_clears_it_when_canonical_present(self):
        # When the canonical value IS explicitly provided, a blank secondary
        # is an intentional clear, not a no-op.
        self.client.patch(
            f"/api/rooms/{self.room.pk}/",
            {"title": {"de": "Biologie", "en": "Biology"}},
            content_type="application/json",
        )
        response = self.client.patch(
            f"/api/rooms/{self.room.pk}/",
            {"title": {"de": "Neu", "en": ""}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.room.refresh_from_db()
        self.assertEqual(self.room.title_de, "Neu")
        self.assertIsNone(self.room.title_en)

    def test_question_and_option_text_map_write_with_sanitizing(self):
        qset = QuestionSet.objects.create(room=self.room, title_de="T")
        response = self.client.post(
            "/api/questions/",
            {
                "question_set": qset.pk,
                "kind": "single_choice",
                "text": {"de": "<p>Hi<script>alert(1)</script></p>", "en": ""},
                "options": [
                    {"text": {"de": "4", "en": "four"}, "is_correct": True},
                    {"text": "5", "is_correct": False},  # legacy string mixed in
                ],
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        # validate_text (HTML sanitizing) still runs, per language.
        self.assertEqual(data["text"], {"de": "<p>Hi</p>", "en": ""})
        self.assertEqual(data["options"][0]["text"], {"de": "4", "en": "four"})
        self.assertEqual(data["options"][1]["text"], {"de": "5", "en": ""})

    def test_canonical_required_field_without_downstream_default_rejects_blank(self):
        # In this app, every translated field is either optional at the
        # model level (Question/AnswerOption.text: blank=True) or has its
        # own default-filling logic downstream (Room/QuestionSet/Section
        # title, via translated_optional_fields) — so none of them ever
        # actually hits the mixin's own canonical-required check through the
        # real API. That check is still real, generic behavior of
        # TranslatedMapMixin (for any future required translated field), so
        # exercise it directly against a minimal serializer that does NOT
        # opt the field out, over Room.title (required at the model level:
        # blank=False).
        class _StrictTitleSerializer(TranslatedMapMixin, serializers.ModelSerializer):
            translated_fields = ("title",)

            class Meta:
                model = Room
                fields: ClassVar = ["id", "title"]

        serializer = _StrictTitleSerializer(data={"title": {"de": "", "en": "B"}})
        self.assertFalse(serializer.is_valid())
        self.assertIn("title", serializer.errors)

    def test_room_blank_canonical_title_gets_timestamped_default_not_400(self):
        # Unlike the synthetic case above, RoomSerializer opts title out of
        # the mixin's required check (translated_optional_fields) because it
        # has its own blank -> timestamped-default logic in validate().
        response = self.client.post(
            "/api/rooms/", {"title": {"de": "", "en": "Keep me"}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        title = response.json()["title"]
        self.assertTrue(title["de"].startswith("Unbenannter Raum vom "))
        self.assertEqual(title["en"], "Keep me")  # untouched by the default

    def test_set_blank_canonical_title_gets_timestamped_default_not_400(self):
        response = self.client.post(
            "/api/question-sets/",
            {"room": self.room.pk, "title": {"de": "", "en": "Keep me"}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        title = response.json()["title"]
        self.assertTrue(title["de"].startswith("Unbenanntes Fragenset vom "))
        self.assertEqual(title["en"], "Keep me")

    def test_section_blank_canonical_title_gets_numbered_default_not_400(self):
        qset = QuestionSet.objects.create(room=self.room, title_de="Set")
        response = self.client.post(
            "/api/sections/",
            {"question_set": qset.pk, "title": {"de": "", "en": "Intro"}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["title"], {"de": "Abschnitt 1", "en": "Intro"})

    def test_title_uniqueness_enforced_on_canonical_language(self):
        first = self.client.post(
            "/api/question-sets/",
            {"room": self.room.pk, "title": {"de": "Termin 1", "en": "Session 1"}},
            content_type="application/json",
        )
        self.assertEqual(first.status_code, 201)
        # Same canonical (de) title, different English — still a clash.
        second = self.client.post(
            "/api/question-sets/",
            {"room": self.room.pk, "title": {"de": "termin 1", "en": "Different"}},
            content_type="application/json",
        )
        self.assertEqual(second.status_code, 400)

    def test_title_de_set_from_map_regardless_of_request_active_language(self):
        # Watch out: modeltranslation re-syncs a bare-assigned title from
        # the active language on save — verify our explicit title_de/_en
        # writes win even when the request's active UI language is "en"
        # (the request would normally set the active language via
        # LocaleMiddleware; force it here since the test client doesn't).
        with translation.override("en"):
            response = self.client.post(
                "/api/rooms/",
                {"title": {"de": "Deutscher Titel", "en": "English Title"}},
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 201)
        room = Room.objects.get(pk=response.json()["id"])
        self.assertEqual(room.title_de, "Deutscher Titel")
        self.assertEqual(room.title_en, "English Title")

    def test_markdown_to_html_conversion_helper(self):
        from rooms.migrations import _mdhtml
        self.assertEqual(_mdhtml.md_to_html(""), "")
        self.assertEqual(_mdhtml.md_to_html(None), "")
        out = _mdhtml.md_to_html("**b** and [x](https://e.org)\n\n- a\n- b")
        self.assertIn("<strong>b</strong>", out)
        self.assertIn('rel="noopener"', out)
        self.assertIn("<ul>", out)
        # already-HTML survives (idempotent-tolerant): tags preserved
        self.assertIn("<strong>x</strong>", _mdhtml.md_to_html("<p><strong>x</strong></p>"))


class AiGenerateLevelsTests(TestCase):
    def test_levels_constant(self):
        self.assertEqual(ai_generate.LEVELS, ("mixed", "basics", "deep"))
        self.assertEqual(ai_generate.DEFAULT_LEVEL, "mixed")

    def test_prompt_mixed_mentions_mixing_levels(self):
        p = ai_generate.build_generate_prompt("Stoff", 5, ["single_choice"], "mixed")
        low = p.lower()
        self.assertIn("misch", low)  # "Mische die kognitiven Ebenen …"
        self.assertIn("transfer", low)

    def test_prompt_basics_focuses_on_recall(self):
        p = ai_generate.build_generate_prompt("Stoff", 5, ["single_choice"], "basics")
        low = p.lower()
        self.assertIn("erinnern", low)
        self.assertIn("verstehen", low)

    def test_prompt_deep_focuses_on_analysis_transfer(self):
        p = ai_generate.build_generate_prompt("Stoff", 5, ["single_choice"], "deep")
        low = p.lower()
        self.assertIn("analyse", low)
        self.assertIn("transfer", low)

    def test_prompt_unknown_level_falls_back_to_mixed(self):
        p = ai_generate.build_generate_prompt("Stoff", 5, ["single_choice"], "bogus")
        self.assertEqual(
            p, ai_generate.build_generate_prompt("Stoff", 5, ["single_choice"], "mixed")
        )

    def test_prompt_declares_unsuitable_reason_contract(self):
        p = ai_generate.build_generate_prompt("Stoff", 5, ["single_choice"], "mixed")
        self.assertIn("unsuitable_reason", p)

    def test_prompt_focus_gives_priority_type_a_higher_share(self):
        # One focus among four types → ~50 % focus, ~17 % each of the rest.
        kinds = ["single_choice", "multiple_choice", "true_false", "open_text"]
        p = ai_generate.build_generate_prompt(
            "Stoff", 5, kinds, "mixed", focus_kinds=["multiple_choice"]
        )
        self.assertIn("Multiple Choice ~50 %", p)
        self.assertIn("Single Choice ~17 %", p)
        self.assertIn("Freitext ~17 %", p)

    def test_prompt_no_focus_is_even_split(self):
        p = ai_generate.build_generate_prompt(
            "Stoff", 5, ["single_choice", "open_text"], "mixed"
        )
        self.assertIn("Single Choice ~50 %", p)
        self.assertIn("Freitext ~50 %", p)

    def test_prompt_all_focus_falls_back_to_even_split(self):
        kinds = ["single_choice", "open_text"]
        p = ai_generate.build_generate_prompt(
            "Stoff", 5, kinds, "mixed", focus_kinds=kinds
        )
        # All-focus carries no priority → even split, same as no focus.
        self.assertIn("Single Choice ~50 %", p)
        self.assertIn("Freitext ~50 %", p)

    def test_true_false_draft_normalised_to_single_choice(self):
        data = {"questions": [
            {"kind": "true_false", "text": "Osnabrück ist die größte Stadt.", "correct": False},
            {"kind": "true_false", "text": "Wasser siedet bei 100 °C.", "correct": True},
        ]}
        drafts = ai_generate.build_drafts(data, ["true_false"], 5)
        self.assertEqual(len(drafts), 2)
        first = drafts[0]
        self.assertEqual(first["kind"], "single_choice")
        self.assertTrue(first["binary_choice"])  # gets the editor template chooser
        self.assertEqual([o["text"] for o in first["options"]], ["Wahr", "Falsch"])
        # correct=False -> Falsch is the correct option
        self.assertFalse(first["options"][0]["is_correct"])
        self.assertTrue(first["options"][1]["is_correct"])
        # correct=True -> Wahr is correct
        self.assertTrue(drafts[1]["options"][0]["is_correct"])

    def test_true_false_falls_back_to_options_shape(self):
        data = {"questions": [
            {"kind": "true_false", "text": "Aussage.",
             "options": [{"text": "Wahr", "is_correct": False},
                         {"text": "Falsch", "is_correct": True}]},
        ]}
        drafts = ai_generate.build_drafts(data, ["true_false"], 5)
        self.assertEqual(drafts[0]["kind"], "single_choice")
        self.assertTrue(drafts[0]["options"][1]["is_correct"])  # Falsch

    def test_true_false_is_an_allowed_generation_kind(self):
        self.assertIn("true_false", ai_generate.ALLOWED_KINDS)
        p = ai_generate.build_generate_prompt("Stoff", 5, ["true_false"], "mixed")
        self.assertIn("true_false", p)
        self.assertIn("correct", p)  # the boolean contract is documented

    def test_prompt_includes_guidance_when_given(self):
        p = ai_generate.build_generate_prompt(
            "Stoff", 5, ["single_choice"], "mixed", "Alltagsbeispiele verwenden"
        )
        self.assertIn("Alltagsbeispiele verwenden", p)
        self.assertIn("Lehrperson", p)  # framed as subordinate teacher wishes

    def test_guidance_is_binding_and_follows_the_material(self):
        # #306: the teacher's wishes come after the material, right before
        # the JSON spec, framed as binding (not "soweit … nicht aufheben").
        p = ai_generate.build_generate_prompt(
            "MATERIALTEXT", 5, ["single_choice"], "mixed",
            "Mindestens eine Frage zu konkreten Zahlen",
        )
        material = p.index("MATERIALTEXT")
        guidance = p.index("Mindestens eine Frage zu konkreten Zahlen")
        spec = p.index("Gib JSON in genau dieser Form")
        self.assertLess(material, guidance)
        self.assertLess(guidance, spec)
        self.assertIn("Verbindliche Vorgaben", p)
        self.assertIn("Vorrang", p)
        self.assertNotIn("heben die obigen Regeln nicht auf", p)
        # The level hint yields to the guidance; format rules stay fixed.
        self.assertIn("soweit die verbindlichen Vorgaben", p)
        self.assertIn("JSON-Format", p[guidance:spec])
        self.assertIn("Vorgaben der Lehrperson", ai_generate.generate_system())

    def test_prompt_omits_guidance_block_when_empty(self):
        p = ai_generate.build_generate_prompt(
            "Stoff", 5, ["single_choice"], "mixed", "   "
        )
        self.assertEqual(
            p, ai_generate.build_generate_prompt("Stoff", 5, ["single_choice"], "mixed")
        )

    def test_prompt_asks_for_exactly_n(self):
        p = ai_generate.build_generate_prompt("Stoff", 5, ["single_choice"], "mixed")
        self.assertIn("Erzeuge genau 5 Fragen", p)
        self.assertNotIn("bis zu", p)
        self.assertNotIn("source_page", p)  # plain text has no pages

    def test_prompt_page_plan_and_structure_hint(self):
        p = ai_generate.build_generate_prompt(
            "=== Folie 2 ===\nStoff", 3, ["single_choice"], "mixed",
            page_plan=[(2, 2), (3, 1)], page_label="Folie",
        )
        self.assertIn("Folie 2: 2, Folie 3: 1", p)
        self.assertIn("Sprechernotizen", p)
        self.assertIn('"source_page"', p)
        # A plan that does not add up falls back to "spread evenly".
        p = ai_generate.build_generate_prompt(
            "x", 3, ["single_choice"], "mixed", page_plan=[(2, 1)], page_label="Seite",
        )
        self.assertNotIn("Seite 2: 1", p)
        self.assertIn("gleichmäßig über die Seiten", p)

    def test_build_drafts_source_page_validated(self):
        data = {"questions": [
            {"kind": "open_text", "text": "A", "source_page": 2},
            {"kind": "open_text", "text": "B", "source_page": "3"},
            {"kind": "open_text", "text": "C", "source_page": 99},
            {"kind": "open_text", "text": "D", "source_page": True},
            {"kind": "open_text", "text": "E"},
            {"kind": "true_false", "text": "F", "correct": True, "source_page": 2.0},
        ]}
        drafts = ai_generate.build_drafts(data, ["open_text", "true_false"], 10, pages={2, 3})
        self.assertEqual(
            [d.get("source_page") for d in drafts], [2, 3, None, None, None, 2]
        )
        # Without known pages nothing is attached.
        drafts = ai_generate.build_drafts(data, ["open_text"], 10)
        self.assertTrue(all("source_page" not in d for d in drafts))

    def test_system_mentions_cognitive_variety_and_declining(self):
        s = ai_generate.generate_system().lower()
        # cognitive variety + "don't invent questions for unusable material"
        self.assertTrue("reflex" in s or "transfer" in s or "analyse" in s)
        self.assertIn("erfind", s)   # "erfinde keine Fragen"
        self.assertIn("keine", s)

    def test_unsuitable_reason_extracts_and_trims(self):
        self.assertEqual(ai_generate.unsuitable_reason({}), "")
        self.assertEqual(ai_generate.unsuitable_reason({"unsuitable_reason": 5}), "")
        self.assertEqual(
            ai_generate.unsuitable_reason({"unsuitable_reason": "  kein Lehrinhalt  "}),
            "kein Lehrinhalt",
        )
        long = "x" * 500
        self.assertEqual(len(ai_generate.unsuitable_reason({"unsuitable_reason": long})), 300)


class CollaboratorsTests(ApiTestCase):
    """Known-collaborators picker for room sharing (#55)."""

    def test_lists_known_collaborators_by_frequency(self):
        eve = self.other
        self.room.owners.add(eve)  # frank + eve share room 1
        bob = User.objects.create_user(username="bob", first_name="Bob")
        with translation.override("de"):
            room2 = Room.objects.create(title="Chemie 101")
        room2.owners.add(self.owner, eve, bob)  # frank + eve + bob share room 2
        User.objects.create_user(username="mallory")  # shares nothing with frank
        data = self.client.get("/api/rooms/collaborators/").json()["collaborators"]
        usernames = [c["username"] for c in data]
        # eve (2 shared rooms) before bob (1); self and non-collaborators excluded.
        self.assertEqual(usernames, ["eve", "bob"])
        self.assertNotIn("frank", usernames)
        self.assertNotIn("mallory", usernames)
        # No e-mail is exposed.
        self.assertEqual(set(data[0]), {"id", "username", "name"})

    def test_requires_auth(self):
        self.client.logout()
        self.assertIn(
            self.client.get("/api/rooms/collaborators/").status_code, (401, 403)
        )


class NormalizeImageTests(SimpleTestCase):
    """Unit tests for rooms.images.normalize_image (no DB)."""

    def _file(self, img, fmt, name):
        buffer = io.BytesIO()
        img.save(buffer, format=fmt)
        buffer.seek(0)
        buffer.name = name
        return buffer

    def _open(self, result):
        return Image.open(io.BytesIO(result.read()))

    def test_large_photo_downscaled_to_webp(self):
        # A noisy 3000x2000 true-color image (many colors → lossy photo path).
        img = Image.effect_noise((3000, 2000), 80).convert("RGB")
        src = self._file(img, "PNG", "photo.png")
        src_size = len(src.getvalue())
        result = normalize_image(src)
        self.assertTrue(result.name.endswith(".webp"))
        out = self._open(result)
        self.assertEqual(out.format, "WEBP")
        self.assertEqual(max(out.size), 1600)
        result.seek(0)
        self.assertLess(len(result.read()), src_size)

    def test_transparent_png_keeps_alpha_lossless(self):
        img = Image.new("RGBA", (500, 500), (0, 128, 0, 0))
        src = self._file(img, "PNG", "logo.png")
        result = normalize_image(src)
        out = self._open(result)
        self.assertEqual(out.format, "WEBP")
        self.assertEqual(out.mode, "RGBA")
        # Fully transparent pixel survives (lossless).
        self.assertEqual(out.getpixel((0, 0))[3], 0)

    def test_small_image_not_upscaled(self):
        img = Image.new("RGB", (400, 300), "green")
        src = self._file(img, "PNG", "small.png")
        result = normalize_image(src)
        out = self._open(result)
        self.assertEqual(out.size, (400, 300))

    def test_few_color_graphic_uses_lossless(self):
        # 8-color flat diagram → lossless path preserves exact colors.
        img = Image.new("RGB", (200, 200), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle((10, 10, 90, 90), fill=(255, 0, 0))
        src = self._file(img, "PNG", "diagram.png")
        result = normalize_image(src)
        out = self._open(result).convert("RGB")
        self.assertEqual(out.getpixel((50, 50)), (255, 0, 0))

    def test_animated_gif_passthrough(self):
        # Distinct RGB fill colors per frame: a "P" image filled via a bare
        # palette index (e.g. Image.new("P", size, i)) has no palette set, so
        # every index renders as black and Pillow's GIF encoder collapses the
        # visually-identical frames down to a single frame (is_animated
        # False) — defeating the point of this test.
        frames = [Image.new("RGB", (100, 100), color) for color in ((255, 0, 0), (0, 255, 0), (0, 0, 255))]
        buffer = io.BytesIO()
        frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:])
        buffer.seek(0)
        buffer.name = "anim.gif"
        original = buffer.getvalue()
        result = normalize_image(buffer)
        result.seek(0)
        self.assertEqual(result.read(), original)

    def test_garbage_raises_invalid_image(self):
        bad = io.BytesIO(b"not an image at all")
        bad.name = "evil.png"
        with self.assertRaises(InvalidImageError):
            normalize_image(bad)

    def test_decompression_bomb_raises_invalid_image(self):
        from unittest import mock

        img = Image.new("RGB", (100, 100), "green")
        src = self._file(img, "PNG", "bomb.png")
        # Force Pillow's decompression-bomb guard to fire on a small image.
        with mock.patch("PIL.Image.MAX_IMAGE_PIXELS", 10), self.assertRaises(
            InvalidImageError
        ):
            normalize_image(src)


class OnboardingSeedTests(TestCase):
    """Structural validity of the seeded example room (#78). The
    whoami-triggered, once-per-user hook is covered in accounts.tests."""

    def setUp(self):
        self.user = User.objects.create_user(username="new_user")
        self.room = seed_example_room(self.user)

    def test_room_owned_by_user_with_one_set(self):
        self.assertIn(self.user, self.room.owners.all())
        self.assertEqual(self.room.owner, self.user)
        self.assertEqual(self.room.question_sets.count(), 1)

    def test_one_question_of_every_kind(self):
        question_set = self.room.question_sets.get()
        kinds = list(question_set.questions.values_list("kind", flat=True))
        # Resolutions and elections belong to committee meetings only, not
        # the example room.
        self.assertEqual(
            sorted(kinds),
            sorted(set(Question.Kind.values) - {"resolution", "election"}),
        )
        self.assertEqual(len(kinds), len(set(kinds)))  # exactly one each

    def test_matrix_is_last_with_axes_edges_and_named_categories(self):
        last = self.room.question_sets.get().questions.order_by("position").last()
        self.assertEqual(last.kind, Question.Kind.MATRIX)
        self.assertTrue(last.matrix_edges)
        self.assertEqual(last.matrix_category_mode, "named")
        self.assertEqual(
            [c["name"] for c in last.matrix_categories],
            [{"de": "Präsenz", "en": "In person"}, {"de": "Digital", "en": "Digital"}],
        )
        self.assertEqual((last.matrix_x_from_de, last.matrix_x_from_en), ("wenig aktivierend", "not activating"))
        self.assertEqual((last.matrix_y_to_de, last.matrix_y_to_en), ("viel Aufwand", "a lot of effort"))

    def test_mindmap_follows_ordering_with_bilingual_root_and_branches(self):
        last = self.room.question_sets.get().questions.get(kind=Question.Kind.MINDMAP)
        self.assertEqual(last.kind, Question.Kind.MINDMAP)
        self.assertEqual((last.mindmap_root_de, last.mindmap_root_en), ("Gute Lehre", "Good teaching"))
        self.assertEqual(
            [(b["text"]["de"], b["text"]["en"]) for b in last.mindmap_seed],
            [("Inhalt", "Content"), ("Methoden", "Methods")],
        )
        self.assertFalse(last.mindmap_rating_mode)
        self.assertFalse(last.wordcloud_ai_enabled)

    def test_every_question_has_bilingual_text(self):
        question_set = self.room.question_sets.get()
        for question in question_set.questions.all():
            self.assertTrue(question.text_de.strip(), question.kind)
            self.assertTrue(question.text_en.strip(), question.kind)

    def test_every_option_has_bilingual_text(self):
        question_set = self.room.question_sets.get()
        options = AnswerOption.objects.filter(question__question_set=question_set)
        self.assertGreater(options.count(), 0)
        for option in options.exclude(question__kind=Question.Kind.LIKERT):
            self.assertTrue(option.text_de.strip())
            self.assertTrue(option.text_en.strip())

    def test_single_choice_has_exactly_one_correct_option(self):
        question = self._question(Question.Kind.SINGLE_CHOICE)
        self.assertEqual(question.options.filter(is_correct=True).count(), 1)
        self.assertEqual(question.options.count(), 3)

    def test_multiple_choice_allows_multiple_with_at_least_two_correct(self):
        question = self._question(Question.Kind.MULTIPLE_CHOICE)
        self.assertTrue(question.allow_multiple)
        self.assertGreaterEqual(question.options.filter(is_correct=True).count(), 2)

    def test_likert_is_negative_first_with_trailing_abstention(self):
        question = self._question(Question.Kind.LIKERT)
        options = list(question.options.all())  # ordered by position
        self.assertFalse(any(o.is_correct for o in options))
        scale = [o for o in options if not o.is_abstention]
        abstentions = [o for o in options if o.is_abstention]
        self.assertEqual(len(scale), 5)
        self.assertEqual(len(abstentions), 1)
        # position 0 = strongest disagreement (low pole); the abstention is last.
        self.assertEqual(scale[0].position, 0)
        # Like the editor's "agreement" preset: only the endpoints have text.
        self.assertEqual((scale[0].text_de, scale[0].text_en), ("Stimme nicht zu", "Disagree"))
        self.assertEqual((scale[-1].text_de, scale[-1].text_en), ("Stimme zu", "Agree"))
        for middle in scale[1:-1]:
            self.assertEqual((middle.text_de, middle.text_en), ("", ""))
        self.assertEqual(abstentions[0].text_de, "Enthaltung")
        self.assertEqual(abstentions[0].text_en, "Abstain")
        self.assertEqual(abstentions[0].position, options[-1].position)

    def test_word_cloud_allows_five_terms(self):
        question = self._question(Question.Kind.WORD_CLOUD)
        self.assertTrue(question.allow_multiple)
        self.assertEqual(question.wordcloud_max_answers, 5)

    def test_word_cloud_and_open_text_have_no_options(self):
        for kind in (Question.Kind.WORD_CLOUD, Question.Kind.OPEN_TEXT):
            question = self._question(kind)
            self.assertEqual(question.options.count(), 0)

    def test_priorities_and_ordering_have_at_least_three_options(self):
        for kind in (Question.Kind.PRIORITIES, Question.Kind.ORDERING):
            question = self._question(kind)
            self.assertGreaterEqual(question.options.count(), 3)

    def _question(self, kind):
        return self.room.question_sets.get().questions.get(kind=kind)


class ExampleResultsSeedTests(TestCase):
    """Example results seeded with the example room (guided tour v3.1): two
    finished runs in the past with answers to every question."""

    def setUp(self):
        self.user = User.objects.create_user(username="seed_results_user")
        self.room = seed_example_room(self.user)
        self.question_set = self.room.question_sets.get()

    def test_two_finished_runs_in_the_past_older_first(self):
        runs = list(self.question_set.runs.order_by("created_at"))
        self.assertEqual(len(runs), 2)
        today = timezone.localdate()
        for run in runs:
            self.assertEqual(run.phase, Run.Phase.FINISHED)
            self.assertIsNotNone(run.ended_at)
            self.assertLess(timezone.localdate(run.created_at), today)
        self.assertLess(runs[0].created_at, runs[1].created_at)

    def test_every_question_answered_in_every_run(self):
        for run in self.question_set.runs.all():
            for question in self.question_set.questions.exclude(
                kind__in=(Question.Kind.MINDMAP, Question.Kind.MATRIX)
            ):
                self.assertTrue(
                    run.votes.filter(question=question).exists(), (run.pk, question.kind)
                )

    def test_seeding_works_with_english_canonical_language(self):
        from django.test import override_settings

        from live.models import MindmapNode

        with override_settings(
            MODELTRANSLATION_DEFAULT_LANGUAGE="en", CONTENT_DEFAULT_LANGUAGE="en"
        ):
            user = User.objects.create_user(username="seed_en_canonical")
            room = seed_example_room(user)
            qset = room.question_sets.get()
            question = qset.questions.get(kind=Question.Kind.MINDMAP)
            for run in qset.runs.all():
                node = MindmapNode.objects.get(run=run, question=question, seed_i18n__text__de="Methoden")
                self.assertEqual(node.children.filter(seeded=False).count(), 4)

    def test_mindmap_contributions_in_both_runs(self):
        from live.models import MindmapContribution, MindmapNode

        question = self.question_set.questions.get(kind=Question.Kind.MINDMAP)
        for run in self.question_set.runs.all():
            nodes = MindmapNode.objects.filter(run=run, question=question)
            self.assertEqual(nodes.filter(seeded=True, parent=None).count(), 2)
            self.assertEqual(nodes.filter(seeded=False).count(), 7)
            total = MindmapContribution.objects.filter(node__in=nodes).count()
            self.assertGreaterEqual(total, 6)
            twice = nodes.get(text="Beispiele")
            self.assertEqual(twice.contributions.count(), 2)
            self.assertEqual(twice.parent.text, "Methoden")
            self.assertEqual(run.votes.filter(question=question).count(), 0)

    def test_matrix_cards_in_both_runs(self):
        from live.models import MatrixCard

        question = self.question_set.questions.get(kind=Question.Kind.MATRIX)
        for run in self.question_set.runs.all():
            cards = MatrixCard.objects.filter(run=run, question=question)
            self.assertEqual(cards.count(), 8)
            self.assertEqual(cards.filter(teacher=True).count(), 1)
            self.assertEqual(cards.filter(stack__isnull=False).count(), 1)
            self.assertGreaterEqual(len(set(cards.values_list("zone", flat=True))), 4)
            self.assertTrue(cards.filter(zone__startswith="e_").exists())
            keys = {c["key"] for c in question.matrix_categories}
            self.assertTrue(set(cards.values_list("category", flat=True)) <= keys)
            self.assertEqual(run.votes.filter(question=question).count(), 0)

    def test_participant_counts_per_run(self):
        older, newer = self.question_set.runs.order_by("created_at")
        single = self.question_set.questions.get(kind=Question.Kind.SINGLE_CHOICE)
        self.assertEqual(older.votes.filter(question=single).count(), 9)
        self.assertEqual(newer.votes.filter(question=single).count(), 12)

    def test_choice_and_text_votes_are_well_formed(self):
        questions = {q.kind: q for q in self.question_set.questions.all()}
        for vote in Vote.objects.filter(question=questions[Question.Kind.SINGLE_CHOICE]):
            self.assertEqual(vote.options.count(), 1)
        for vote in Vote.objects.filter(question=questions[Question.Kind.LIKERT]):
            self.assertEqual(vote.options.count(), 1)
        for vote in Vote.objects.filter(question=questions[Question.Kind.MULTIPLE_CHOICE]):
            self.assertGreaterEqual(vote.options.count(), 1)
        for kind in (Question.Kind.WORD_CLOUD, Question.Kind.OPEN_TEXT):
            for vote in Vote.objects.filter(question=questions[kind]):
                self.assertTrue(vote.text.strip(), kind)

    def test_priorities_rows_complete_and_within_budget(self):
        question = self.question_set.questions.get(kind=Question.Kind.PRIORITIES)
        option_ids = set(question.options.values_list("pk", flat=True))
        votes = Vote.objects.filter(question=question)
        self.assertTrue(votes.exists())
        for vote in votes:
            scores = list(vote.priority_scores.all())
            self.assertEqual({s.option_id for s in scores}, option_ids)
            self.assertLessEqual(sum(s.points for s in scores), 100)

    def test_ordering_responses_are_full_permutations(self):
        question = self.question_set.questions.get(kind=Question.Kind.ORDERING)
        option_ids = set(question.options.values_list("pk", flat=True))
        votes = Vote.objects.filter(question=question)
        self.assertTrue(votes.exists())
        for vote in votes:
            responses = list(vote.ordering_responses.all())
            self.assertEqual({r.option_id for r in responses}, option_ids)
            self.assertEqual(
                sorted(r.position for r in responses), list(range(len(option_ids)))
            )

    def test_results_endpoint_lists_both_runs(self):
        self.client.force_login(self.user)
        response = self.client.get(f"/api/question-sets/{self.question_set.pk}/results/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["results"]), 2)


class SetTypeModelTests(TestCase):
    def test_new_set_defaults_to_live_poll(self):
        room = Room.objects.create(title="R")
        qs = QuestionSet.objects.create(room=room, title="S")
        self.assertEqual(qs.type, QuestionSet.SetType.LIVE_POLL)
        self.assertEqual(qs.type, "live_poll")

    def test_quiz_time_limit_and_run_quiz_ends_at_default_to_none(self):
        # #75: overall time limit for Quiz-Block runs is opt-in.
        from live.models import Run

        room = Room.objects.create(title="R")
        qs = QuestionSet.objects.create(room=room, title="S")
        self.assertIsNone(qs.quiz_time_limit)

        run = Run.objects.create(question_set=qs)
        self.assertIsNone(run.quiz_ends_at)

    def test_present_results_after_defaults_to_true(self):
        # #75: post-run results walkthrough is opt-out, not opt-in.
        room = Room.objects.create(title="R")
        qs = QuestionSet.objects.create(room=room, title="S")
        self.assertTrue(qs.present_results_after)

    def test_allow_back_navigation_and_shuffle_questions_defaults(self):
        # #75 (Quiz-Block Phase 2): back-nav is opt-out, shuffling is opt-in.
        room = Room.objects.create(title="R")
        qs = QuestionSet.objects.create(room=room, title="S")
        self.assertTrue(qs.allow_back_navigation)
        self.assertFalse(qs.shuffle_questions)


class SelfCheckTokenModelTests(TestCase):
    """#75 Phase 3 (Lernkontrolle): permanent publish link, mirroring
    share_token/enable_sharing/disable_sharing."""

    def test_enable_self_check_sets_token_and_is_idempotent(self):
        room = Room.objects.create(title="R")
        qs = QuestionSet.objects.create(room=room, title="S")
        self.assertIsNone(qs.self_check_token)

        qs.enable_self_check()
        self.assertIsNotNone(qs.self_check_token)
        # secrets.token_urlsafe(16)[:32] -> 22 chars, well under max_length=32,
        # same as share_token.
        self.assertLessEqual(len(qs.self_check_token), 32)
        self.assertGreater(len(qs.self_check_token), 0)

        token = qs.self_check_token
        qs.enable_self_check()
        self.assertEqual(qs.self_check_token, token)

    def test_disable_self_check_clears_token(self):
        room = Room.objects.create(title="R")
        qs = QuestionSet.objects.create(room=room, title="S")
        qs.enable_self_check()
        self.assertIsNotNone(qs.self_check_token)

        qs.disable_self_check()
        self.assertIsNone(qs.self_check_token)


class SetTypeRulesTests(TestCase):
    def test_allowed_kinds_permissive_types(self):
        allk = tuple(k for k, _ in Question.Kind.choices if k not in ("resolution", "election"))
        self.assertEqual(set(set_types.allowed_kinds("live_poll")), set(allk))
        # Mindmap is a shared live activity: live polls only.
        self.assertEqual(
            set(set_types.allowed_kinds("self_paced")),
            set(allk) - {"mindmap", "matrix"},
        )

    def test_allowed_kinds_self_check(self):
        self.assertEqual(
            set(set_types.allowed_kinds("self_check")),
            {"single_choice", "multiple_choice", "ordering", "open_text"},
        )


class QuestionKindGatingTests(ApiTestCase):
    # Reuses the authed owner client (self.owner/self.room) from ApiTestCase.

    def _create_q(self, qs, kind, **extra):
        return self.client.post(
            "/api/questions/",
            {
                "question_set": qs.pk,
                "kind": kind,
                "text": {"de": "F", "en": "Q"},
                "options": [
                    {"text": {"de": "A", "en": "A"}, "is_correct": True},
                    {"text": {"de": "B", "en": "B"}},
                ],
                **extra,
            },
            content_type="application/json",
        )

    def test_disallowed_kind_for_self_check_rejected(self):
        qs = QuestionSet.objects.create(room=self.room, title="S", type="self_check")
        r = self._create_q(qs, "likert")  # likert not allowed in self_check
        self.assertEqual(r.status_code, 400)

    def test_open_text_in_self_check_without_solution_is_allowed(self):
        # No hard requirement: the editor shows a bypassable warning (#75).
        qs = QuestionSet.objects.create(room=self.room, title="S", type="self_check")
        r = self.client.post(
            "/api/questions/",
            {
                "question_set": qs.pk,
                "kind": "open_text",
                "text": {"de": "F", "en": "Q"},
                "options": [],
            },
            content_type="application/json",
        )
        self.assertEqual(r.status_code, 201)
        r2 = self.client.post(
            "/api/questions/",
            {
                "question_set": qs.pk,
                "kind": "open_text",
                "text": {"de": "F", "en": "Q"},
                "options": [],
                "model_solution": "Paris",
            },
            content_type="application/json",
        )
        self.assertEqual(r2.status_code, 201)

    def test_all_kinds_allowed_in_live_poll(self):
        qs = QuestionSet.objects.create(room=self.room, title="S", type="live_poll")
        self.assertEqual(self._create_q(qs, "single_choice").status_code, 201)

    def test_self_check_open_text_forces_participant_feedback(self):
        qs = QuestionSet.objects.create(room=self.room, title="S", type="self_check")
        r = self.client.post(
            "/api/questions/",
            {
                "question_set": qs.pk,
                "kind": "open_text",
                "text": {"de": "F", "en": "Q"},
                "options": [],
                "model_solution": "Paris",
                "participant_feedback": False,  # client tries to turn it off
            },
            content_type="application/json",
        )
        self.assertEqual(r.status_code, 201)
        self.assertTrue(Question.objects.get(pk=r.json()["id"]).participant_feedback)

class SetTypeApiTests(ApiTestCase):
    # Reuses the authed owner client (self.owner/self.room) from ApiTestCase.

    def test_create_with_type(self):
        r = self.client.post("/api/question-sets/", {
            "room": self.room.pk, "title": "S", "type": "self_paced",
        }, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["type"], "self_paced")

    def test_type_defaults_to_live_poll(self):
        r = self.client.post("/api/question-sets/", {
            "room": self.room.pk, "title": "S",
        }, content_type="application/json")
        self.assertEqual(r.json()["type"], "live_poll")

    def test_type_is_immutable_on_update(self):
        qs = QuestionSet.objects.create(room=self.room, title="S", type="live_poll")
        r = self.client.patch(f"/api/question-sets/{qs.pk}/", {
            "type": "self_paced",
        }, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        qs.refresh_from_db()
        self.assertEqual(qs.type, "live_poll")  # unchanged

    def test_quiz_time_limit_on_self_paced_create(self):
        r = self.client.post("/api/question-sets/", {
            "room": self.room.pk, "title": "S", "type": "self_paced",
            "quiz_time_limit": 300,
        }, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["quiz_time_limit"], 300)

    def test_present_results_after_create_false_stores_false(self):
        # #75: serializer round-trips the opt-out explicitly.
        r = self.client.post("/api/question-sets/", {
            "room": self.room.pk, "title": "S", "type": "self_paced",
            "present_results_after": False,
        }, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertFalse(r.json()["present_results_after"])
        qs = QuestionSet.objects.get(pk=r.json()["id"])
        self.assertFalse(qs.present_results_after)

    def test_allow_back_navigation_and_shuffle_questions_create_non_default(self):
        # #75 (Quiz-Block Phase 2): serializer round-trips both opt-outs/opt-ins.
        r = self.client.post("/api/question-sets/", {
            "room": self.room.pk, "title": "S", "type": "self_paced",
            "allow_back_navigation": False,
            "shuffle_questions": True,
        }, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertFalse(r.json()["allow_back_navigation"])
        self.assertTrue(r.json()["shuffle_questions"])
        qs = QuestionSet.objects.get(pk=r.json()["id"])
        self.assertFalse(qs.allow_back_navigation)
        self.assertTrue(qs.shuffle_questions)

    def test_quiz_time_limit_nulled_for_live_poll_create(self):
        r = self.client.post("/api/question-sets/", {
            "room": self.room.pk, "title": "S", "type": "live_poll",
            "quiz_time_limit": 300,
        }, content_type="application/json")
        self.assertEqual(r.status_code, 201)
        qs = QuestionSet.objects.get(pk=r.json()["id"])
        self.assertIsNone(qs.quiz_time_limit)

    def test_quiz_time_limit_patch_persists_on_self_paced(self):
        qs = QuestionSet.objects.create(room=self.room, title="S", type="self_paced")
        r = self.client.patch(f"/api/question-sets/{qs.pk}/", {
            "quiz_time_limit": 600,
        }, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        qs.refresh_from_db()
        self.assertEqual(qs.quiz_time_limit, 600)

    def test_quiz_time_limit_rejects_non_positive(self):
        qs = QuestionSet.objects.create(room=self.room, title="S", type="self_paced")
        r = self.client.patch(f"/api/question-sets/{qs.pk}/", {
            "quiz_time_limit": 0,
        }, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        r = self.client.patch(f"/api/question-sets/{qs.pk}/", {
            "quiz_time_limit": -5,
        }, content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_quiz_time_limit_patch_to_null_clears_it(self):
        qs = QuestionSet.objects.create(
            room=self.room, title="S", type="self_paced", quiz_time_limit=300,
        )
        r = self.client.patch(f"/api/question-sets/{qs.pk}/", {
            "quiz_time_limit": None,
        }, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        qs.refresh_from_db()
        self.assertIsNone(qs.quiz_time_limit)

    def test_quiz_time_limit_unchanged_when_not_in_patch(self):
        qs = QuestionSet.objects.create(
            room=self.room, title="S", type="self_paced", quiz_time_limit=300,
        )
        r = self.client.patch(f"/api/question-sets/{qs.pk}/", {
            "title": "New title",
        }, content_type="application/json")
        self.assertEqual(r.status_code, 200)
        qs.refresh_from_db()
        self.assertEqual(qs.quiz_time_limit, 300)


class SelfCheckPublishStatsApiTests(ApiTestCase):
    """#75 Phase 3 (Lernkontrolle): owner actions to publish/unpublish a
    self_check set and read/reset its anonymous attempt stats."""

    def setUp(self):
        super().setUp()
        self.question_set = QuestionSet.objects.create(
            room=self.room, title="Lernkontrolle", type="self_check"
        )

    def publish(self):
        return self.client.post(
            f"/api/question-sets/{self.question_set.pk}/self-check/publish/"
        )

    def unpublish(self):
        return self.client.post(
            f"/api/question-sets/{self.question_set.pk}/self-check/unpublish/"
        )

    def stats(self, method="get"):
        url = f"/api/question-sets/{self.question_set.pk}/self-check/stats/"
        return getattr(self.client, method)(url)

    def test_publish_returns_token_and_is_idempotent(self):
        response = self.publish()
        self.assertEqual(response.status_code, 200)
        token = response.json()["self_check_token"]
        self.assertTrue(token)
        # Publishing again keeps the same token (link stays stable).
        response = self.publish()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["self_check_token"], token)

    def test_publish_rejects_non_self_check_set(self):
        live_poll = QuestionSet.objects.create(
            room=self.room, title="Runde", type="live_poll"
        )
        response = self.client.post(
            f"/api/question-sets/{live_poll.pk}/self-check/publish/"
        )
        self.assertEqual(response.status_code, 400)

    def test_unpublish_clears_token(self):
        self.publish()
        response = self.unpublish()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["self_check_token"])
        self.question_set.refresh_from_db()
        self.assertIsNone(self.question_set.self_check_token)

    def test_stats_empty(self):
        response = self.stats()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"attempts": 0, "correct": 0, "scored": 0, "ratio": None},
        )

    def test_stats_aggregates_attempts(self):
        from live.models import SelfCheckAttempt

        SelfCheckAttempt.objects.create(
            question_set=self.question_set, correct=3, scored=4
        )
        SelfCheckAttempt.objects.create(
            question_set=self.question_set, correct=1, scored=2
        )
        response = self.stats()
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["attempts"], 2)
        self.assertEqual(payload["correct"], 4)
        self.assertEqual(payload["scored"], 6)
        self.assertAlmostEqual(payload["ratio"], 4 / 6)

    def test_stats_delete_resets_attempts(self):
        from live.models import SelfCheckAttempt

        SelfCheckAttempt.objects.create(
            question_set=self.question_set, correct=3, scored=4
        )
        response = self.stats(method="delete")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"attempts": 0, "correct": 0, "scored": 0, "ratio": None},
        )
        self.assertEqual(
            SelfCheckAttempt.objects.filter(question_set=self.question_set).count(), 0
        )

    def test_non_owner_gets_404(self):
        self.client.force_login(self.other)
        self.assertEqual(self.publish().status_code, 404)
        self.assertEqual(self.unpublish().status_code, 404)
        self.assertEqual(self.stats().status_code, 404)


class GenerationJobModelTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="frank")
        self.room = Room.objects.create(title="Bio 101")

    def test_defaults_and_is_active(self):
        from .models import GenerationJob

        qs = QuestionSet.objects.create(room=self.room, title="T")
        job = GenerationJob.objects.create(
            question_set=qs, created_by=self.user, source_text="Stoff", kinds=["open_text"],
        )
        self.assertEqual(job.status, GenerationJob.Status.PENDING)
        self.assertEqual(job.drafts, [])
        self.assertFalse(job.truncated)
        self.assertTrue(job.is_active)
        job.status = GenerationJob.Status.DONE
        self.assertFalse(job.is_active)

    def test_new_fields_defaults(self):
        from .models import GenerationJob

        qs = QuestionSet.objects.create(room=self.room, title="T2")
        job = GenerationJob.objects.create(
            question_set=qs, created_by=self.user, source_text="x")
        self.assertEqual(job.pages, 0)
        self.assertEqual(job.density, 1.0)
        self.assertEqual(job.target_count, 0)
        self.assertFalse(job.reviewed)

    def test_source_defaults_to_ai(self):
        from .models import GenerationJob

        qs = QuestionSet.objects.create(room=self.room, title="T3")
        job = GenerationJob.objects.create(
            question_set=qs, created_by=self.user, source_text="x")
        self.assertEqual(job.source, "ai")
        self.assertEqual(job.skipped, [])


class GenerationChunkingTests(TestCase):
    def test_chunk_splits_on_whitespace_and_caps(self):
        from .generation import chunk_text
        text = " ".join(f"wort{i}" for i in range(1000))  # ~ many words
        chunks, truncated = chunk_text(text, chunk_chars=50, max_chunks=3)
        self.assertEqual(len(chunks), 3)
        self.assertTrue(truncated)
        self.assertTrue(all(len(c) <= 110 for c in chunks))  # grows up to 2*chunk_chars
        self.assertNotIn("  ", " ".join(chunks))

    def test_chunk_no_truncation_when_it_fits(self):
        from .generation import chunk_text
        chunks, truncated = chunk_text("a b c", chunk_chars=1000, max_chunks=40)
        self.assertEqual(chunks, ["a b c"])
        self.assertFalse(truncated)

    def test_chunk_grows_to_cover_whole_doc_without_truncation(self):
        from .generation import chunk_text
        # 900 chars: more than max_chunks*chunk_chars (500) would hold at the
        # base size, but within the 2*chunk_chars-grown budget (1000) — so
        # growth is required, and is enough, to avoid truncation.
        text = "w " * 450
        chunks, truncated = chunk_text(text, chunk_chars=100, max_chunks=5)
        self.assertFalse(truncated)
        self.assertLessEqual(len(chunks), 5)
        self.assertEqual("".join(c.replace(" ", "") for c in chunks),
                         text.replace(" ", ""))  # nothing dropped

    def test_chunk_truncates_only_beyond_grown_budget(self):
        from .generation import chunk_text
        text = "w " * 100000  # far over 2*chunk_chars*max_chunks
        chunks, truncated = chunk_text(text, chunk_chars=100, max_chunks=5)
        self.assertTrue(truncated)
        self.assertEqual(len(chunks), 5)

    def test_build_chunks_cuts_only_at_page_markers(self):
        from .generation import build_chunks
        pages = [f"=== Folie {i} ===\n" + f"Satz {i}. " * 12 for i in range(1, 7)]
        text = "\n\n".join(pages)
        chunks, truncated = build_chunks(text, chunk_chars=250, max_chunks=40)
        self.assertFalse(truncated)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            # Every chunk starts at a marker and holds whole slides.
            self.assertTrue(chunk.text.startswith("=== Folie "))
            for number, weight in chunk.pages:
                self.assertEqual(weight, 1.0)
                self.assertIn(pages[number - 1].strip(), chunk.text)
        self.assertEqual(sum(c.weight for c in chunks), 6)

    def test_build_chunks_title_slide_has_no_weight(self):
        from .generation import build_chunks
        text = "=== Folie 1 ===\nTitel\n\n=== Folie 2 ===\n" + "Inhalt " * 20
        chunks, _ = build_chunks(text, chunk_chars=12000, max_chunks=40)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].pages, [(1, 0.0), (2, 1.0)])
        self.assertEqual(chunks[0].label, "Folie")

    def test_build_chunks_short_pages_only_fall_back_to_all(self):
        from .generation import build_chunks
        text = "=== Seite 1 ===\nA\n\n=== Seite 2 ===\nB"
        chunks, _ = build_chunks(text, chunk_chars=12000, max_chunks=40)
        self.assertEqual(chunks[0].weight, 2)

    def test_build_chunks_splits_an_oversized_page_with_its_marker(self):
        from .generation import build_chunks
        text = "=== Folie 3 ===\n" + "wort " * 200
        chunks, _ = build_chunks(text, chunk_chars=100, max_chunks=40)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(c.text.startswith("=== Folie 3 ===\n") for c in chunks))
        self.assertAlmostEqual(sum(c.weight for c in chunks), 1.0)

    def test_build_chunks_without_markers_weights_by_length(self):
        from .generation import build_chunks
        chunks, _ = build_chunks("a b c", chunk_chars=1000, max_chunks=40)
        self.assertEqual([c.text for c in chunks], ["a b c"])
        self.assertEqual(chunks[0].pages, [])
        self.assertEqual(chunks[0].weight, 5)

    def test_largest_remainder_sums_exactly(self):
        from .generation import largest_remainder
        self.assertEqual(largest_remainder(5, [1, 1]), [3, 2])  # not round()'s 2+2
        self.assertEqual(largest_remainder(7, [3, 1, 0]), [5, 2, 0])
        self.assertEqual(largest_remainder(4, [0, 0]), [2, 2])
        for total in range(20):
            self.assertEqual(sum(largest_remainder(total, [2.5, 1, 0.3, 4])), total)

    def test_spread_distributes_small_totals_evenly(self):
        from .generation import spread
        self.assertEqual(spread(4, [1] * 9), [0, 1, 0, 1, 0, 1, 0, 1, 0])
        self.assertEqual(spread(18, [1] * 9), [2] * 9)
        self.assertEqual(sum(spread(7, [1, 0.5, 2])), 7)

    def test_call_plan_skips_pages_already_covered(self):
        from .generation import call_plan
        quotas = {2: 2, 3: 1, 4: 2}
        self.assertEqual(call_plan(quotas, [], 3), [(2, 2), (3, 1)])
        existing = [{"source_page": 2}, {"source_page": 4}, {}]
        # page 2: 1 left, page 4: 1 left; the unattributed draft fills page 2.
        self.assertEqual(call_plan(quotas, existing, 5), [(3, 1), (4, 1)])

    def test_merge_drafts_dedupes_by_normalised_text(self):
        from .generation import merge_drafts
        existing = [{"kind": "open_text", "text": "Was ist Usability?"}]
        new = [
            {"kind": "open_text", "text": "  was ist usability? "},  # dup (norm)
            {"kind": "open_text", "text": "Was ist Ergonomie?"},     # new
        ]
        out = merge_drafts(existing, new)
        self.assertEqual([d["text"] for d in out],
                         ["Was ist Usability?", "Was ist Ergonomie?"])

    def test_merge_drafts_skips_empty_text(self):
        from .generation import merge_drafts, norm_question
        self.assertEqual(norm_question(""), "")          # empty -> falsy key
        out = merge_drafts([], [
            {"kind": "open_text", "text": "   "},          # blank -> skipped
            {"kind": "open_text", "text": "Echte Frage?"}, # kept
        ])
        self.assertEqual([d["text"] for d in out], ["Echte Frage?"])


class GenerationWorkerTests(TransactionTestCase):
    """Uses TransactionTestCase (not TestCase) because run_generation_job()
    calls connections.close_all() to get a fresh DB connection (needed when
    it later runs on a worker thread) — inside the default TestCase's
    wrapping transaction that raises "Cannot open a new connection in an
    atomic block" (see ConcurrentStartRunTests in live/tests.py)."""

    def setUp(self):
        super().setUp()
        from .models import GenerationJob
        self.user = User.objects.create_user(username="frank")
        self.room = Room.objects.create(title="Bio 101")
        self.GenerationJob = GenerationJob
        self.qs = QuestionSet.objects.create(room=self.room, title="T")

    def _job(self, text):
        return self.GenerationJob.objects.create(
            question_set=self.qs, created_by=self.user, source_text=text,
            kinds=["open_text"], level="mixed",
        )

    def test_processes_all_chunks_and_dedupes(self):
        from unittest import mock

        from django.test import override_settings

        from . import generation
        job = self._job("A " * 100 + " B " * 100)  # forces 2 chunks at small chunk size
        job.target_count = 2  # one question per chunk
        job.save(update_fields=["target_count"])
        replies = [
            {"questions": [{"kind": "open_text", "text": "Frage 1"}]},
            {"questions": [{"kind": "open_text", "text": "Frage 1"}]},  # dup across chunks
            {"questions": [{"kind": "open_text", "text": "Frage 1"}]},  # top-up: still a dup
        ]
        with override_settings(**AI_ON, AI_CHUNK_CHARS=210, AI_GEN_MAX_CHUNKS=40), \
             mock.patch("rooms.generation.ai.chat_json", side_effect=replies):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, self.GenerationJob.Status.DONE)
        self.assertEqual(job.total_chunks, 2)
        self.assertEqual(job.done_chunks, 2)
        self.assertEqual([d["text"] for d in job.drafts], ["Frage 1"])  # deduped

    def test_sweep_orphaned_jobs_fails_running_jobs(self):
        # A RUNNING job whose worker died with the previous process is
        # reclaimed by the startup sweep (which runs in a thread off the ASGI
        # loop, hence the connections.close_all() path this class requires).
        from . import generation
        job = self._job("x")
        self.GenerationJob.objects.filter(pk=job.id).update(
            status=self.GenerationJob.Status.RUNNING
        )
        generation.sweep_orphaned_jobs()
        job.refresh_from_db()
        self.assertEqual(job.status, self.GenerationJob.Status.FAILED)
        self.assertIn("Neustart", job.error)

    def test_truncation_sets_flag_and_notice(self):
        from unittest import mock

        from django.test import override_settings

        from . import generation
        job = self._job("x " * 500)  # many chunks
        with override_settings(**AI_ON, AI_CHUNK_CHARS=20, AI_GEN_MAX_CHUNKS=2), \
             mock.patch("rooms.generation.ai.chat_json",
                        return_value={"questions": [{"kind": "open_text", "text": "F"}]}):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertTrue(job.truncated)
        self.assertEqual(job.total_chunks, 2)  # capped
        self.assertIn("überschreit", job.notice.lower())

    def test_unsuitable_reason_surfaces_when_no_questions(self):
        from unittest import mock

        from django.test import override_settings

        from . import generation
        from .views import _job_payload
        job = self._job("Inhaltsverzeichnis")
        reply = {"questions": [], "unsuitable_reason": "  Nur ein Inhaltsverzeichnis.  "}
        with override_settings(**AI_ON), \
             mock.patch("rooms.generation.ai.chat_json", return_value=reply):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, self.GenerationJob.Status.DONE)
        self.assertEqual(job.drafts, [])
        self.assertEqual(job.unsuitable_reason, "Nur ein Inhaltsverzeichnis.")
        self.assertEqual(
            _job_payload(job)["unsuitable_reason"], "Nur ein Inhaltsverzeichnis."
        )

    def test_unsuitable_reason_is_dropped_when_questions_exist(self):
        from unittest import mock

        from django.test import override_settings

        from . import generation
        from .views import _job_payload
        job = self._job("Stoff")
        reply = {
            "questions": [{"kind": "open_text", "text": "Frage 1"}],
            "unsuitable_reason": "Teile sind unbrauchbar.",
        }
        with override_settings(**AI_ON), \
             mock.patch("rooms.generation.ai.chat_json", return_value=reply):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(len(job.drafts), 1)
        self.assertEqual(job.unsuitable_reason, "")
        self.assertEqual(_job_payload(job)["unsuitable_reason"], "")

    def test_no_unsuitable_reason_when_the_model_gives_none(self):
        from unittest import mock

        from django.test import override_settings

        from . import generation
        job = self._job("Stoff")
        with override_settings(**AI_ON), \
             mock.patch("rooms.generation.ai.chat_json", return_value={"questions": []}):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.unsuitable_reason, "")

    def test_chunk_error_is_skipped(self):
        from unittest import mock

        from basicbar_integrations.ai import AIError
        from django.test import override_settings

        from . import generation
        job = self._job("A " * 100 + " B " * 100)
        job.target_count = 2  # one question per chunk
        job.save(update_fields=["target_count"])
        with override_settings(**AI_ON, AI_CHUNK_CHARS=210, AI_GEN_MAX_CHUNKS=40), \
             mock.patch("rooms.generation.ai.chat_json",
                        side_effect=[AIError("boom"),
                                     {"questions": [{"kind": "open_text", "text": "F2"}]}]):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, self.GenerationJob.Status.DONE)
        self.assertEqual([d["text"] for d in job.drafts], ["F2"])
        self.assertEqual(job.done_chunks, 2)

    def test_cancel_observed_mid_run_stays_cancelled(self):
        from unittest import mock

        from django.test import override_settings

        from . import generation
        job = self._job("A " * 100 + " B " * 100)  # forces 2+ chunks at small chunk size

        def cancel_then_reply(*args, **kwargs):
            self.GenerationJob.objects.filter(pk=job.id).update(
                status=self.GenerationJob.Status.CANCELLED
            )
            return {"questions": [{"kind": "open_text", "text": "Frage 1"}]}

        with override_settings(**AI_ON, AI_CHUNK_CHARS=50, AI_GEN_MAX_CHUNKS=40), \
             mock.patch("rooms.generation.ai.chat_json", side_effect=cancel_then_reply):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, self.GenerationJob.Status.CANCELLED)

    def test_target_count_distributed_and_capped(self):
        from unittest import mock

        from django.test import override_settings

        from . import generation
        job = self._job("A " * 100 + " B " * 100)  # 2 chunks at small size
        job.target_count = 2
        job.save(update_fields=["target_count"])
        replies = [
            {"questions": [{"kind": "open_text", "text": "F1"},
                           {"kind": "open_text", "text": "F2"}]},
            {"questions": [{"kind": "open_text", "text": "F3"}]},
        ]
        with override_settings(**AI_ON, AI_CHUNK_CHARS=210, AI_GEN_MAX_CHUNKS=40), \
             mock.patch("rooms.generation.ai.chat_json", side_effect=replies):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, self.GenerationJob.Status.DONE)
        self.assertEqual(len(job.drafts), 2)  # capped at target_count

    def test_cancel_during_last_chunk_not_overwritten_with_done(self):
        from unittest import mock

        from django.test import override_settings

        from . import generation
        job = self._job("A B C")  # a single chunk with a generous chunk size

        def cancel_then_reply(*args, **kwargs):
            self.GenerationJob.objects.filter(pk=job.id).update(
                status=self.GenerationJob.Status.CANCELLED
            )
            return {"questions": [{"kind": "open_text", "text": "Frage 1"}]}

        with override_settings(**AI_ON, AI_CHUNK_CHARS=1000, AI_GEN_MAX_CHUNKS=40), \
             mock.patch("rooms.generation.ai.chat_json", side_effect=cancel_then_reply):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, self.GenerationJob.Status.CANCELLED)


    def _numbered_replies(self, calls):
        """A chat_json stand-in that returns exactly as many new, distinct
        questions as the prompt asks for, recording each call."""
        import re
        counter = iter(range(1, 1000))

        def reply(system, prompt, **kwargs):
            count = int(re.search(r"Erzeuge genau (\d+) Fragen", prompt).group(1))
            calls.append({"count": count, "prompt": prompt, **kwargs})
            return {"questions": [
                {"kind": "open_text", "text": f"Frage {next(counter)}"}
                for _ in range(count)
            ]}
        return reply

    def test_per_call_cap_loops_until_target(self):
        # #309: one call for all questions outgrew timeout/max_tokens; the
        # quota is now fetched in calls of at most AI_GEN_PER_CALL questions.
        from unittest import mock

        from django.test import override_settings

        from . import generation
        job = self._job("Stoff " * 50)  # a single chunk
        job.target_count = 12
        job.save(update_fields=["target_count"])
        calls = []
        with override_settings(**AI_ON, AI_GEN_PER_CALL=5, AI_MAX_TOKENS=2000), \
             mock.patch("rooms.generation.ai.chat_json",
                        side_effect=self._numbered_replies(calls)):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, self.GenerationJob.Status.DONE)
        self.assertEqual(len(job.drafts), 12)
        self.assertEqual([c["count"] for c in calls], [5, 5, 2])
        self.assertTrue(all(c["max_tokens"] <= 2000 for c in calls))
        # Follow-up calls list what already exists so the model adds new ones.
        self.assertNotIn("wiederhole", calls[0]["prompt"])
        self.assertIn("- Frage 1\n", calls[1]["prompt"])
        self.assertIn("- Frage 10\n", calls[2]["prompt"])

    def test_per_call_loop_stops_when_nothing_new(self):
        from unittest import mock

        from django.test import override_settings

        from . import generation
        job = self._job("Stoff " * 50)
        job.target_count = 18
        job.save(update_fields=["target_count"])
        reply = {"questions": [{"kind": "open_text", "text": "Immer dieselbe"}]}
        with override_settings(**AI_ON, AI_GEN_PER_CALL=5), \
             mock.patch("rooms.generation.ai.chat_json", return_value=reply) as chat:
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, self.GenerationJob.Status.DONE)
        self.assertEqual(len(job.drafts), 1)
        # Second call added nothing → stop; one top-up call (#304) adds
        # nothing either → the run ends.
        self.assertEqual(chat.call_count, 3)

    def test_all_calls_timing_out_fails_with_german_reason(self):
        # #302: no drafts + failed calls → FAILED with an actionable reason
        # instead of DONE with "0 questions generated".
        from unittest import mock

        from basicbar_integrations.ai import AIError
        from django.test import override_settings

        from . import generation
        job = self._job("A " * 100 + " B " * 100)  # 2 chunks
        job.target_count = 4
        job.save(update_fields=["target_count"])
        with override_settings(**AI_ON, AI_CHUNK_CHARS=210, AI_GEN_MAX_CHUNKS=40), \
             mock.patch("rooms.generation.ai.chat_json",
                        side_effect=AIError("AI request failed: timed out")):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, self.GenerationJob.Status.FAILED)
        self.assertEqual(job.drafts, [])
        self.assertEqual(job.error, generation.ERROR_MESSAGES["timeout"])
        self.assertIn("nicht rechtzeitig", job.error)
        self.assertNotIn("AI request", job.error)

    def test_partial_failure_stays_done_with_plain_notice(self):
        from unittest import mock

        from basicbar_integrations.ai import AIError
        from django.test import override_settings

        from . import generation
        job = self._job("A " * 100 + " B " * 100)  # 2 chunks
        job.target_count = 2
        job.save(update_fields=["target_count"])
        with override_settings(**AI_ON, AI_CHUNK_CHARS=210, AI_GEN_MAX_CHUNKS=40), \
             mock.patch("rooms.generation.ai.chat_json",
                        side_effect=[{"questions": [{"kind": "open_text", "text": "F1"}]},
                                     AIError("AI request failed: HTTP Error 502")]):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, self.GenerationJob.Status.DONE)
        self.assertEqual([d["text"] for d in job.drafts], ["F1"])
        self.assertEqual(job.notice, generation.PARTIAL_FAILURE_NOTICE)
        self.assertNotIn("Abschnitt", job.notice)

    def test_classify_error(self):
        import json
        from urllib import error as urlerror

        from basicbar_integrations.ai import AIError

        from . import generation

        def wrapped(cause):
            try:
                raise AIError(f"AI request failed: {cause}") from cause
            except AIError as exc:
                return exc

        self.assertEqual(generation.classify_error(wrapped(TimeoutError("timed out"))), "timeout")
        self.assertEqual(
            generation.classify_error(wrapped(urlerror.URLError(TimeoutError()))), "timeout"
        )
        self.assertEqual(
            generation.classify_error(wrapped(json.JSONDecodeError("Expecting ','", "{", 1))),
            "truncated",
        )
        self.assertEqual(
            generation.classify_error(wrapped(urlerror.URLError("refused"))), "unavailable"
        )
        self.assertEqual(
            generation.classify_error(AIError("empty response from model")), "truncated"
        )
        self.assertEqual(generation.classify_error(AIError("strange")), "other")

    def _deck(self, bodies):
        return "\n\n".join(
            f"=== Folie {i} ===\n{body}" for i, body in enumerate(bodies, start=1)
        )

    def test_quota_follows_content_slides_and_top_up_reaches_target(self):
        # #304: a title slide gets no quota, the content slides share the
        # target exactly; the model returning one question short is topped up.
        import re
        from unittest import mock

        from django.test import override_settings

        from . import generation
        body = "Inhalt " * 30
        job = self._job(self._deck(["Titel", body, body, body]))
        job.target_count = 4
        job.save(update_fields=["target_count"])
        calls = []
        counter = iter(range(1, 100))

        def reply(system, prompt, **kwargs):
            count = int(re.search(r"Erzeuge genau (\d+) Fragen", prompt).group(1))
            calls.append({"count": count, "prompt": prompt})
            # First call returns one question too few.
            n = count - 1 if len(calls) == 1 else count
            return {"questions": [
                {"kind": "open_text", "text": f"Frage {next(counter)}", "source_page": 2}
                for _ in range(n)
            ]}

        with override_settings(**AI_ON, AI_GEN_PER_CALL=5), \
             mock.patch("rooms.generation.ai.chat_json", side_effect=reply):
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, self.GenerationJob.Status.DONE)
        self.assertEqual(len(job.drafts), 4)
        self.assertEqual(calls[0]["count"], 4)
        # Spread over the content slides 2–4, never the title slide.
        self.assertIn("Folie 2: 1, Folie 3: 2, Folie 4: 1", calls[0]["prompt"])
        self.assertNotIn("Folie 1:", calls[0]["prompt"])
        self.assertIn('"source_page"', calls[0]["prompt"])
        self.assertEqual(job.drafts[0]["source_page"], 2)
        # The follow-up asks for what is still missing.
        self.assertEqual(sum(c["count"] for c in calls[1:]), 1)

    def test_payload_page_label(self):
        from .views import _job_payload
        self.assertEqual(_job_payload(self._job("=== Folie 1 ===\nA"))["page_label"], "slide")
        self.assertEqual(_job_payload(self._job("=== Seite 1 ===\nA"))["page_label"], "page")
        self.assertEqual(_job_payload(self._job("eingefügt"))["page_label"], "")

    def test_top_up_is_limited(self):
        from unittest import mock

        from django.test import override_settings

        from . import generation
        job = self._job("Stoff " * 50)
        job.target_count = 10
        job.save(update_fields=["target_count"])
        counter = iter(range(1, 100))

        def one_each(system, prompt, **kwargs):
            return {"questions": [{"kind": "open_text", "text": f"F {next(counter)}"}]}

        with override_settings(**AI_ON, AI_GEN_PER_CALL=5), \
             mock.patch("rooms.generation.ai.chat_json", side_effect=one_each) as chat:
            generation.run_generation_job(job.id)
        job.refresh_from_db()
        # 3 regular calls (ceil(10/5)+1) + TOPUP_CALLS, one question each.
        self.assertEqual(chat.call_count, 3 + generation.TOPUP_CALLS)
        self.assertEqual(len(job.drafts), 3 + generation.TOPUP_CALLS)

    def test_max_tokens_per_call_bounded_by_setting(self):
        from django.test import override_settings

        from . import generation
        with override_settings(AI_MAX_TOKENS=20000):
            self.assertLess(generation.call_max_tokens(5), 20000)
        with override_settings(AI_MAX_TOKENS=1000):
            self.assertEqual(generation.call_max_tokens(5), 1000)


class MatrixAuthoringTests(ApiTestCase):
    """Four-field matrix question kind: axis labels, categories, set-type
    gating and transfer."""

    AXES: ClassVar = {
        "matrix_x_from": {"de": "altbacken", "en": "dated"},
        "matrix_x_to": {"de": "modern", "en": "modern"},
        "matrix_y_from": {"de": "unnuetz", "en": ""},
        "matrix_y_to": {"de": "nuetzlich", "en": ""},
    }

    def setUp(self):
        super().setUp()
        self.question_set = QuestionSet.objects.create(room=self.room, title_de="Live")

    def _create(self, question_set=None, **overrides):
        payload = {
            "question_set": (question_set or self.question_set).pk,
            "kind": "matrix",
            "text": {"de": "<p>Wo ordnen Sie das ein?</p>", "en": ""},
            "options": [],
            **self.AXES,
        }
        payload.update(overrides)
        return self.client.post("/api/questions/", payload, content_type="application/json")

    def test_create_round_trips_axis_labels(self):
        response = self._create()
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual(data["kind"], "matrix")
        for field, value in self.AXES.items():
            self.assertEqual(data[field], value)
        self.assertFalse(data["matrix_edges"])
        self.assertFalse(data["matrix_descriptions"])
        self.assertEqual(data["matrix_max_per_person"], 10)
        self.assertEqual(data["matrix_category_mode"], "off")
        self.assertEqual(data["matrix_categories"], [])

    def test_every_canonical_axis_label_required(self):
        for field in self.AXES:
            response = self._create(**{field: {"de": "", "en": "x"}})
            self.assertEqual(response.status_code, 400, field)
            self.assertIn(field, response.json())

    def test_label_length_limited(self):
        response = self._create(matrix_x_from={"de": "x" * 41, "en": ""})
        self.assertEqual(response.status_code, 400)
        self.assertIn("matrix_x_from", response.json())

    def test_partial_update_keeps_labels(self):
        created = self._create().json()
        response = self.client.patch(
            f"/api/questions/{created['id']}/", {"matrix_edges": True},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["matrix_edges"])
        self.assertEqual(response.json()["matrix_x_from"], self.AXES["matrix_x_from"])

    def test_named_categories_stored_as_language_maps(self):
        response = self._create(
            matrix_category_mode="named",
            matrix_categories=[
                {"key": "blue", "name": "Idee"},
                {"key": "orange", "name": {"de": "Risiko", "en": "Risk"}},
            ],
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            response.json()["matrix_categories"],
            [
                {"key": "blue", "name": {"de": "Idee", "en": ""}},
                {"key": "orange", "name": {"de": "Risiko", "en": "Risk"}},
            ],
        )

    def test_colors_mode_drops_names(self):
        response = self._create(
            matrix_category_mode="colors",
            matrix_categories=[
                {"key": "blue", "name": "Idee"}, {"key": "green", "name": "Plan"},
            ],
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            response.json()["matrix_categories"],
            [
                {"key": "blue", "name": {"de": "", "en": ""}},
                {"key": "green", "name": {"de": "", "en": ""}},
            ],
        )

    def test_mode_off_clears_categories(self):
        response = self._create(
            matrix_category_mode="off",
            matrix_categories=[{"key": "blue"}, {"key": "green"}],
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["matrix_categories"], [])

    def test_invalid_categories_rejected(self):
        named = lambda *keys: [{"key": k, "name": k} for k in keys]
        cases = {
            "unknown key": ("named", named("blue", "pink")),
            "duplicate key": ("named", named("blue", "blue")),
            "seven entries": (
                "named", named("blue", "orange", "green", "red", "purple", "sky", "blue"),
            ),
            "single entry": ("named", named("blue")),
            "no entries": ("colors", []),
            "named without name": (
                "named", [{"key": "blue", "name": "A"}, {"key": "green", "name": ""}],
            ),
            "name too long": (
                "named", [{"key": "blue", "name": "x" * 41}, {"key": "green", "name": "B"}],
            ),
            "not a list": ("named", "blue"),
        }
        for label, (mode, categories) in cases.items():
            response = self._create(
                matrix_category_mode=mode, matrix_categories=categories
            )
            self.assertEqual(response.status_code, 400, label)
            self.assertIn("matrix_categories", response.json(), label)

    def test_six_categories_allowed(self):
        keys = ["blue", "orange", "green", "red", "purple", "sky"]
        response = self._create(
            matrix_category_mode="named",
            matrix_categories=[{"key": k, "name": k} for k in keys],
        )
        self.assertEqual(response.status_code, 201, response.content)

    def test_switching_mode_revalidates_stored_categories(self):
        created = self._create(
            matrix_category_mode="named",
            matrix_categories=[{"key": "blue", "name": "A"}, {"key": "green", "name": "B"}],
        ).json()
        response = self.client.patch(
            f"/api/questions/{created['id']}/", {"matrix_category_mode": "colors"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json()["matrix_categories"],
            [
                {"key": "blue", "name": {"de": "", "en": ""}},
                {"key": "green", "name": {"de": "", "en": ""}},
            ],
        )

    def test_max_per_person_bounds(self):
        for bad in (0, 101):
            response = self._create(matrix_max_per_person=bad)
            self.assertEqual(response.status_code, 400, bad)
            self.assertIn("matrix_max_per_person", response.json())
        for ok in (1, 100):
            self.assertEqual(self._create(matrix_max_per_person=ok).status_code, 201, ok)

    def test_no_options_allowed(self):
        response = self._create(options=[{"text": {"de": "a", "en": ""}}])
        self.assertEqual(response.status_code, 400)

    def test_only_allowed_in_live_polls(self):
        for set_type in ("self_paced", "self_check"):
            qs = QuestionSet.objects.create(room=self.room, title=set_type, type=set_type)
            response = self._create(question_set=qs)
            self.assertEqual(response.status_code, 400, set_type)
            self.assertIn("kind", response.json())

    def test_helpers(self):
        from . import matrix

        question = Question(kind="matrix")
        self.assertEqual(matrix.category_keys(question), [])
        self.assertEqual(matrix.allowed_zones(question), ("q1", "q2", "q3", "q4"))
        question.matrix_edges = True
        self.assertEqual(len(matrix.allowed_zones(question)), 8)
        question.matrix_category_mode = "colors"
        question.matrix_categories = [{"key": "blue", "name": {}}, {"key": "red", "name": {}}]
        self.assertEqual(matrix.category_keys(question), ["blue", "red"])
        question.matrix_category_mode = "off"
        self.assertEqual(matrix.category_keys(question), [])

    def _matrix_question(self):
        return Question.objects.create(
            question_set=self.question_set,
            kind="matrix",
            text_de="<p>Wo?</p>", text_en="<p>Where?</p>",
            matrix_x_from_de="alt", matrix_x_from_en="old",
            matrix_x_to_de="neu", matrix_x_to_en="new",
            matrix_y_from_de="schlecht", matrix_y_from_en="bad",
            matrix_y_to_de="gut", matrix_y_to_en="good",
            matrix_edges=True, matrix_descriptions=True, matrix_max_per_person=7,
            matrix_category_mode="named",
            matrix_categories=[
                {"key": "blue", "name": {"de": "Idee", "en": "Idea"}},
                {"key": "orange", "name": {"de": "Risiko", "en": ""}},
            ],
        )

    def _assert_same_matrix(self, question):
        self.assertEqual(question.kind, "matrix")
        self.assertEqual(
            [(question.matrix_x_from_de, question.matrix_x_from_en),
             (question.matrix_x_to_de, question.matrix_x_to_en),
             (question.matrix_y_from_de, question.matrix_y_from_en),
             (question.matrix_y_to_de, question.matrix_y_to_en)],
            [("alt", "old"), ("neu", "new"), ("schlecht", "bad"), ("gut", "good")],
        )
        self.assertTrue(question.matrix_edges)
        self.assertTrue(question.matrix_descriptions)
        self.assertEqual(question.matrix_max_per_person, 7)
        self.assertEqual(question.matrix_category_mode, "named")
        self.assertEqual(
            question.matrix_categories,
            [{"key": "blue", "name": {"de": "Idee", "en": "Idea"}},
             {"key": "orange", "name": {"de": "Risiko", "en": ""}}],
        )

    def test_duplicate_set_copies_matrix(self):
        from .transfer import duplicate_set

        self._matrix_question()
        clone = duplicate_set(self.question_set, self.room)
        self._assert_same_matrix(clone.questions.get())

    def test_export_import_roundtrip(self):
        from .transfer import export_set, import_set

        self._matrix_question()
        data = export_set(self.question_set)
        exported = data["questions"][0]
        self.assertEqual(exported["matrix_x_from"], {"de": "alt", "en": "old"})
        self.assertEqual(exported["matrix_max_per_person"], 7)
        imported = import_set(self.room, data)
        self._assert_same_matrix(imported.questions.get())

    def test_import_sanitises_invalid_categories(self):
        from .transfer import import_set

        imported = import_set(self.room, {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Fremd", "en": ""},
            "questions": [{
                "kind": "matrix",
                "text": {"de": "<p>Q</p>", "en": ""},
                "matrix_x_from": {"de": "a" * 80, "en": ""},
                "matrix_max_per_person": 500,
                "matrix_category_mode": "named",
                "matrix_categories": [{"key": "pink", "name": "x"}, {"key": "blue"}],
            }],
        })
        question = imported.questions.get()
        self.assertEqual(question.matrix_category_mode, "off")
        self.assertEqual(question.matrix_categories, [])
        self.assertEqual(question.matrix_max_per_person, 10)
        self.assertEqual(len(question.matrix_x_from_de), 40)


class MatrixFinalReviewTests(MatrixAuthoringTests):
    """Whole-branch review fixes: move guard, import gating, kind changes."""

    def test_move_with_matrix_cards_blocked(self):
        from live.models import MatrixCard

        question = Question.objects.get(pk=self._create().json()["id"])
        target = QuestionSet.objects.create(room=self.room, title="Andere")
        run = Run.objects.create(question_set=self.question_set)
        for teacher in (False, True):
            MatrixCard.objects.all().delete()
            MatrixCard.objects.create(
                run=run, question=question, title="C", zone="q1", x=0.5, y=0.5,
                token=None if teacher else ParticipantToken.objects.create(room=self.room),
                teacher=teacher,
            )
            response = self.client.post(
                f"/api/questions/{question.pk}/move/", {"question_set": target.pk},
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 409, teacher)
            question.refresh_from_db()
            self.assertEqual(question.question_set, self.question_set)

    def test_move_matrix_without_cards_allowed(self):
        question = Question.objects.get(pk=self._create().json()["id"])
        target = QuestionSet.objects.create(room=self.room, title="Andere")
        response = self.client.post(
            f"/api/questions/{question.pk}/move/", {"question_set": target.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_set_has_results_counts_matrix_cards(self):
        from live.models import MatrixCard

        question = Question.objects.get(pk=self._create().json()["id"])
        run = Run.objects.create(question_set=self.question_set)
        MatrixCard.objects.create(
            run=run, question=question, title="C", zone="q1", x=0.5, y=0.5,
            token=ParticipantToken.objects.create(room=self.room),
        )
        listing = self.client.get(f"/api/question-sets/?room={self.room.pk}").json()
        self.assertTrue(listing["results"][0]["has_results"])

    def test_import_rejects_matrix_outside_live_poll(self):
        from .transfer import import_set

        with self.assertRaises(serializers.ValidationError):
            import_set(self.room, {
                "format": "abstimmbar-set-v2",
                "title": {"de": "Quiz", "en": ""},
                "type": "self_paced",
                "questions": [{"kind": "matrix", "text": {"de": "<p>Q</p>", "en": ""}}],
            })

    def test_non_matrix_kinds_normalise_matrix_fields(self):
        created = self._create(kind="single_choice").json()
        response = self.client.patch(
            f"/api/questions/{created['id']}/",
            {"matrix_category_mode": "colors", "matrix_categories": [{"junk": 1}]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        question = Question.objects.get(pk=created["id"])
        self.assertEqual(question.matrix_category_mode, "off")
        self.assertEqual(question.matrix_categories, [])

    def test_kind_change_to_matrix_revalidates_stored_categories(self):
        from live.state import build_payloads

        created = self._create(kind="single_choice").json()
        # Junk that reached the database some other way (legacy rows).
        Question.objects.filter(pk=created["id"]).update(
            matrix_category_mode="colors", matrix_categories=[{"junk": 1}]
        )
        response = self.client.patch(
            f"/api/questions/{created['id']}/", {"kind": "matrix", **self.AXES},
            content_type="application/json",
        )
        self.assertIn(response.status_code, (200, 400), response.content)
        question = Question.objects.get(pk=created["id"])
        if response.status_code == 200:
            for category in question.matrix_categories:
                self.assertIn(category["key"], matrix.MATRIX_PALETTE)
        else:
            self.assertEqual(question.kind, "single_choice")
        build_payloads(self.room)  # must not raise


class MindmapAuthoringTests(ApiTestCase):
    """Mindmap question kind (stage 1, Task 1): settings, predefined
    branches (seed), set-type gating and transfer."""

    def setUp(self):
        super().setUp()
        self.question_set = QuestionSet.objects.create(room=self.room, title_de="Live")

    def _create(self, question_set=None, **overrides):
        payload = {
            "question_set": (question_set or self.question_set).pk,
            "kind": "mindmap",
            "text": {"de": "<p>Was gehört zu Nachhaltigkeit?</p>", "en": ""},
            "options": [],
        }
        payload.update(overrides)
        return self.client.post("/api/questions/", payload, content_type="application/json")

    def _update(self, question, **fields):
        return self.client.patch(
            f"/api/questions/{question['id']}/", fields, content_type="application/json"
        )

    def test_create_with_defaults(self):
        response = self._create()
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual(data["kind"], "mindmap")
        self.assertEqual(data["mindmap_root"], {"de": "", "en": ""})
        self.assertEqual(data["mindmap_depth"], 5)
        self.assertEqual(data["mindmap_max_per_person"], 10)
        self.assertFalse(data["mindmap_descriptions"])
        self.assertTrue(data["mindmap_highlight_duplicates"])
        self.assertEqual(data["mindmap_seed"], [])
        self.assertEqual(data["options"], [])

    def test_root_label_is_translatable(self):
        response = self._create(mindmap_root={"de": "Nachhaltigkeit", "en": "Sustainability"})
        self.assertEqual(response.status_code, 201, response.content)
        question = Question.objects.get(pk=response.json()["id"])
        self.assertEqual(question.mindmap_root_de, "Nachhaltigkeit")
        self.assertEqual(question.mindmap_root_en, "Sustainability")
        self.assertEqual(
            response.json()["mindmap_root"], {"de": "Nachhaltigkeit", "en": "Sustainability"}
        )

    def test_root_label_max_length(self):
        response = self._create(mindmap_root={"de": "x" * 61, "en": ""})
        self.assertEqual(response.status_code, 400)
        self.assertIn("mindmap_root", response.json())

    def test_options_rejected(self):
        response = self._create(options=[{"text": "A"}, {"text": "B"}])
        self.assertEqual(response.status_code, 400)
        self.assertIn("options", response.json())

    def test_settings_saved(self):
        response = self._create(
            mindmap_depth=3, mindmap_max_per_person=0,
            mindmap_descriptions=True, mindmap_highlight_duplicates=False,
        )
        self.assertEqual(response.status_code, 201, response.content)
        question = Question.objects.get(pk=response.json()["id"])
        self.assertEqual(question.mindmap_depth, 3)
        self.assertEqual(question.mindmap_max_per_person, 0)
        self.assertTrue(question.mindmap_descriptions)
        self.assertFalse(question.mindmap_highlight_duplicates)

    def test_depth_range(self):
        for bad in (0, 9):
            response = self._create(mindmap_depth=bad)
            self.assertEqual(response.status_code, 400, bad)
            self.assertIn("mindmap_depth", response.json())
        for ok in (1, 8):
            self.assertEqual(self._create(mindmap_depth=ok).status_code, 201, ok)

    def test_max_per_person_not_negative(self):
        response = self._create(mindmap_max_per_person=-1)
        self.assertEqual(response.status_code, 400)
        self.assertIn("mindmap_max_per_person", response.json())

    def test_seed_is_normalised(self):
        seed = [
            {"text": "  Ökologie ", "children": [
                {"text": "Klima   schutz", "description": " CO2 ", "children": []},
            ]},
            {"text": "Soziales", "description": "", "extra": "dropped"},
        ]
        response = self._create(mindmap_seed=seed)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            response.json()["mindmap_seed"],
            [
                {"text": {"de": "Ökologie", "en": ""},
                 "description": {"de": "", "en": ""}, "children": [
                    {"text": {"de": "Klima schutz", "en": ""},
                     "description": {"de": "CO2", "en": ""}, "children": []},
                ]},
                {"text": {"de": "Soziales", "en": ""},
                 "description": {"de": "", "en": ""}, "children": []},
            ],
        )

    def test_seed_bilingual_maps(self):
        seed = [
            {"text": {"de": " Ökologie ", "en": "Ecology  "},
             "description": {"de": "Umwelt", "en": "Environment"}, "children": [
                {"text": {"de": "Klima", "en": ""}, "children": []},
            ]},
        ]
        response = self._create(mindmap_seed=seed)
        self.assertEqual(response.status_code, 201, response.content)
        stored = response.json()["mindmap_seed"]
        self.assertEqual(stored[0]["text"], {"de": "Ökologie", "en": "Ecology"})
        self.assertEqual(
            stored[0]["description"], {"de": "Umwelt", "en": "Environment"}
        )
        self.assertEqual(stored[0]["children"][0]["text"], {"de": "Klima", "en": ""})

    def test_seed_bilingual_validation(self):
        cases = {
            "canonical term missing": [{"text": {"de": "", "en": "Ecology"}}],
            "translation too long": [{"text": {"de": "a", "en": "x" * 61}}],
            "translated description too long": [
                {"text": "a", "description": {"de": "", "en": "d" * 201}}
            ],
            "duplicate canonical": [
                {"text": {"de": "Klima", "en": "Climate"}},
                {"text": {"de": "klima", "en": "Weather"}},
            ],
        }
        for label, seed in cases.items():
            response = self._create(mindmap_seed=seed)
            self.assertEqual(response.status_code, 400, label)
            self.assertIn("mindmap_seed", response.json(), label)
        # Same translation under different canonical terms is fine: only the
        # canonical term is the merge key.
        response = self._create(mindmap_seed=[
            {"text": {"de": "Klima", "en": "Climate"}},
            {"text": {"de": "Wetter", "en": "Climate"}},
        ])
        self.assertEqual(response.status_code, 201, response.content)

    def test_seed_rejects_invalid_structures(self):
        cases = {
            "not a list": "Ökologie",
            "empty term": [{"text": "  "}],
            "too long": [{"text": "x" * 61}],
            "description too long": [{"text": "a", "description": "d" * 201}],
            "duplicate siblings": [{"text": "Klima"}, {"text": " klima "}],
            "children not a list": [{"text": "a", "children": "b"}],
            "too many": [{"text": f"t{i}"} for i in range(101)],
        }
        for label, seed in cases.items():
            response = self._create(mindmap_seed=seed)
            self.assertEqual(response.status_code, 400, label)
            self.assertIn("mindmap_seed", response.json(), label)

    def test_seed_depth_limited_by_mindmap_depth(self):
        seed = [{"text": "a", "children": [{"text": "b", "children": [{"text": "c"}]}]}]
        self.assertEqual(self._create(mindmap_depth=2, mindmap_seed=seed).status_code, 400)
        self.assertEqual(self._create(mindmap_depth=3, mindmap_seed=seed).status_code, 201)

    def test_same_term_under_different_parents_allowed(self):
        seed = [
            {"text": "a", "children": [{"text": "x"}]},
            {"text": "b", "children": [{"text": "X"}]},
        ]
        self.assertEqual(self._create(mindmap_seed=seed).status_code, 201)

    def test_lowering_depth_below_existing_seed_rejected(self):
        seed = [{"text": "a", "children": [{"text": "b"}]}]
        created = self._create(mindmap_seed=seed).json()
        response = self._update(created, mindmap_depth=1)
        self.assertEqual(response.status_code, 400)
        self.assertIn("mindmap_seed", response.json())

    def test_editor_save_needs_no_options(self):
        created = self._create().json()
        response = self._update(
            created, text={"de": "<p>Neu</p>", "en": ""}, options=[],
            mindmap_seed=[{"text": "Ast"}],
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            response.json()["mindmap_seed"][0]["text"], {"de": "Ast", "en": ""}
        )

    def test_only_allowed_in_live_polls(self):
        for set_type in ("self_paced", "self_check"):
            qs = QuestionSet.objects.create(room=self.room, title=set_type, type=set_type)
            response = self._create(question_set=qs)
            self.assertEqual(response.status_code, 400, set_type)
            self.assertIn("kind", response.json())

    def _mindmap_question(self, question_set=None):
        return Question.objects.create(
            question_set=question_set or self.question_set,
            kind="mindmap",
            text_de="<p>Begriffe?</p>", text_en="<p>Terms?</p>",
            mindmap_root_de="Wurzel", mindmap_root_en="Root",
            mindmap_depth=3, mindmap_max_per_person=4,
            mindmap_descriptions=True, mindmap_highlight_duplicates=False,
            mindmap_seed=[{"text": {"de": "a", "en": "A"},
                           "description": {"de": "d", "en": "D"}, "children": [
                {"text": {"de": "b", "en": ""}, "description": {"de": "", "en": ""},
                 "children": []}]}],
        )

    def _assert_same_mindmap(self, question):
        self.assertEqual(question.kind, "mindmap")
        self.assertEqual(question.mindmap_root_de, "Wurzel")
        self.assertEqual(question.mindmap_root_en, "Root")
        self.assertEqual(question.mindmap_depth, 3)
        self.assertEqual(question.mindmap_max_per_person, 4)
        self.assertTrue(question.mindmap_descriptions)
        self.assertFalse(question.mindmap_highlight_duplicates)
        self.assertEqual(
            question.mindmap_seed,
            [{"text": {"de": "a", "en": "A"},
              "description": {"de": "d", "en": "D"}, "children": [
                {"text": {"de": "b", "en": ""}, "description": {"de": "", "en": ""},
                 "children": []}]}],
        )
        self.assertEqual(question.options.count(), 0)

    def test_duplicate_set_copies_mindmap(self):
        from .transfer import duplicate_set

        self._mindmap_question()
        clone = duplicate_set(self.question_set, self.room)
        self._assert_same_mindmap(clone.questions.get())

    def test_export_import_roundtrip(self):
        from .transfer import export_set, import_set

        self._mindmap_question()
        data = export_set(self.question_set)
        exported = data["questions"][0]
        self.assertEqual(exported["mindmap_root"], {"de": "Wurzel", "en": "Root"})
        self.assertEqual(exported["mindmap_depth"], 3)
        self.assertEqual(exported["mindmap_seed"][0]["text"], {"de": "a", "en": "A"})
        imported = import_set(self.room, data)
        self._assert_same_mindmap(imported.questions.get())

    def test_import_legacy_string_seed_becomes_maps(self):
        from .transfer import import_set

        imported = import_set(self.room, {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Alt", "en": ""},
            "questions": [{
                "kind": "mindmap",
                "text": {"de": "<p>Q</p>", "en": ""},
                "mindmap_seed": [
                    {"text": "Wind", "description": "Rotoren", "children": []},
                    # Foreign instance with another canonical language: the
                    # term is kept (promoted), not dropped.
                    {"text": {"de": "", "en": "Sun"}, "children": []},
                ],
            }],
        })
        self.assertEqual(
            imported.questions.get().mindmap_seed,
            [
                {"text": {"de": "Wind", "en": ""},
                 "description": {"de": "Rotoren", "en": ""}, "children": []},
                {"text": {"de": "Sun", "en": "Sun"},
                 "description": {"de": "", "en": ""}, "children": []},
            ],
        )

    def test_import_sanitises_foreign_mindmap(self):
        from .transfer import import_set

        imported = import_set(self.room, {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Fremd", "en": ""},
            "questions": [{
                "kind": "mindmap",
                "text": {"de": "<p>Q</p>", "en": ""},
                "mindmap_root": {"de": "w" * 80, "en": ""},
                "mindmap_depth": 42,
                "mindmap_max_per_person": -3,
                "mindmap_seed": [
                    {"text": "x" * 80, "children": [{"text": "too deep?"}]},
                    {"text": "X" * 80},
                    "junk",
                    {"text": ""},
                ],
                "options": [{"text": "ignored"}],
            }],
        })
        question = imported.questions.get()
        self.assertEqual(len(question.mindmap_root_de), 60)
        self.assertEqual(question.mindmap_depth, 5)
        self.assertEqual(question.mindmap_max_per_person, 10)
        self.assertEqual(
            question.mindmap_seed,
            [{"text": {"de": "x" * 60, "en": ""}, "description": {"de": "", "en": ""},
              "children": [
                {"text": {"de": "too deep?", "en": ""},
                 "description": {"de": "", "en": ""}, "children": []}]}],
        )
        self.assertEqual(question.options.count(), 0)

    def test_0052_migrates_string_seeds_to_maps(self):
        import importlib

        from django.apps import apps as django_apps

        mod = importlib.import_module("rooms.migrations.0052_mindmap_seed_i18n")
        legacy = Question.objects.create(
            question_set=self.question_set, kind="mindmap", text_de="<p>Q</p>",
            mindmap_seed=[{"text": "Wind", "description": "Rotoren", "children": [
                {"text": "Offshore", "children": []}]}],
        )
        already = Question.objects.create(
            question_set=self.question_set, kind="mindmap", text_de="<p>Q2</p>",
            mindmap_seed=[{"text": {"de": "Sonne", "en": "Sun"},
                           "description": {"de": "", "en": ""}, "children": []}],
        )
        mod.forwards(django_apps, None)
        legacy.refresh_from_db()
        already.refresh_from_db()
        self.assertEqual(
            legacy.mindmap_seed,
            [{"text": {"de": "Wind", "en": ""},
              "description": {"de": "Rotoren", "en": ""}, "children": [
                {"text": {"de": "Offshore", "en": ""},
                 "description": {"de": "", "en": ""}, "children": []}]}],
        )
        self.assertEqual(already.mindmap_seed[0]["text"], {"de": "Sonne", "en": "Sun"})

    def test_import_rejects_mindmap_outside_live_poll(self):
        from .transfer import import_set

        with self.assertRaises(serializers.ValidationError):
            import_set(self.room, {
                "format": "abstimmbar-set-v2",
                "title": {"de": "Quiz", "en": ""},
                "type": "self_paced",
                "questions": [{"kind": "mindmap", "text": {"de": "<p>Q</p>", "en": ""}}],
            })

    def test_move_into_self_paced_set_rejected(self):
        question = self._mindmap_question()
        target = QuestionSet.objects.create(room=self.room, title="Quiz", type="self_paced")
        response = self.client.post(
            f"/api/questions/{question.pk}/move/", {"question_set": target.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        question.refresh_from_db()
        self.assertEqual(question.question_set, self.question_set)

    def test_move_with_mindmap_contributions_blocked(self):
        question = self._mindmap_question()
        target = QuestionSet.objects.create(room=self.room, title="Andere")
        run = Run.objects.create(question_set=self.question_set)
        node = MindmapNode.objects.create(run=run, question=question, text="A", text_key="a")
        MindmapContribution.objects.create(
            node=node, token=ParticipantToken.objects.create(room=self.room)
        )
        response = self.client.post(
            f"/api/questions/{question.pk}/move/", {"question_set": target.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 409)
        question.refresh_from_db()
        self.assertEqual(question.question_set, self.question_set)

    def test_import_keeps_other_kinds_the_set_type_disallows(self):
        # Only mindmap is a hard reject; legacy files with other kinds a set
        # type would not offer in the editor still import (no regression).
        from .transfer import import_set

        imported = import_set(self.room, {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Alt", "en": ""},
            "type": "self_check",
            "questions": [{"kind": "word_cloud", "text": {"de": "<p>W</p>", "en": ""}}],
        })
        self.assertEqual(imported.questions.get().kind, "word_cloud")

    def test_set_list_has_results_uses_exists_subqueries(self):
        question = self._mindmap_question()
        response = self.client.get(f"/api/question-sets/?room={self.room.pk}")
        self.assertFalse(response.json()["results"][0]["has_results"])
        run = Run.objects.create(question_set=self.question_set)
        token = ParticipantToken.objects.create(room=self.room)
        for i in range(3):
            node = MindmapNode.objects.create(
                run=run, question=question, text=f"A{i}", text_key=f"a{i}"
            )
            MindmapContribution.objects.create(node=node, token=token)
        response = self.client.get(f"/api/question-sets/?room={self.room.pk}")
        self.assertTrue(response.json()["results"][0]["has_results"])
        from .views import QuestionSetViewSet

        view = QuestionSetViewSet()
        view.request = type("R", (), {"user": self.owner, "query_params": {}})()
        sql = str(view.get_queryset().query).upper()
        self.assertIn("EXISTS", sql)
        # No multiplying JOIN over runs/votes/contributions.
        self.assertNotIn("COUNT(DISTINCT \"LIVE_", sql)

    def test_copy_into_self_paced_set_rejected(self):
        question = self._mindmap_question()
        target = QuestionSet.objects.create(room=self.room, title="Quiz", type="self_paced")
        response = self.client.post(
            f"/api/question-sets/{target.pk}/copy-questions/",
            {"question_ids": [question.pk]}, content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(target.questions.count(), 0)

    def test_after_question_not_offered(self):
        question = self._mindmap_question()
        response = self.client.post(
            f"/api/questions/{question.pk}/add-after/", {}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)


class MindmapRatingSettingsTests(ApiTestCase):
    """Mindmap rating phase (Task 1): the four authoring settings."""

    def setUp(self):
        super().setUp()
        self.question_set = QuestionSet.objects.create(room=self.room, title_de="Live")

    def _create(self, **overrides):
        payload = {
            "question_set": self.question_set.pk,
            "kind": "mindmap",
            "text": {"de": "<p>Q?</p>", "en": ""},
            "options": [],
        }
        payload.update(overrides)
        return self.client.post("/api/questions/", payload, content_type="application/json")

    def test_defaults(self):
        data = self._create().json()
        self.assertEqual(data["mindmap_rating_mode"], "")
        self.assertEqual(data["mindmap_rating_budget"], 5)
        self.assertTrue(data["mindmap_rating_multi"])
        self.assertFalse(data["mindmap_rating_live"])

    def test_settings_saved(self):
        response = self._create(
            mindmap_rating_mode="updown", mindmap_rating_budget=12,
            mindmap_rating_multi=False, mindmap_rating_live=True,
        )
        self.assertEqual(response.status_code, 201, response.content)
        question = Question.objects.get(pk=response.json()["id"])
        self.assertEqual(question.mindmap_rating_mode, "updown")
        self.assertEqual(question.mindmap_rating_budget, 12)
        self.assertFalse(question.mindmap_rating_multi)
        self.assertTrue(question.mindmap_rating_live)

    def test_mode_choices(self):
        for ok in ("", "points", "updown"):
            self.assertEqual(self._create(mindmap_rating_mode=ok).status_code, 201, ok)
        response = self._create(mindmap_rating_mode="stars")
        self.assertEqual(response.status_code, 400)
        self.assertIn("mindmap_rating_mode", response.json())

    def test_budget_range(self):
        for bad in (0, 51, -1):
            response = self._create(mindmap_rating_budget=bad)
            self.assertEqual(response.status_code, 400, bad)
            self.assertIn("mindmap_rating_budget", response.json())
        for ok in (1, 50):
            self.assertEqual(self._create(mindmap_rating_budget=ok).status_code, 201, ok)

    def _rated_question(self):
        return Question.objects.create(
            question_set=self.question_set, kind="mindmap", text_de="<p>Q</p>",
            mindmap_rating_mode="points", mindmap_rating_budget=7,
            mindmap_rating_multi=False, mindmap_rating_live=True,
        )

    def _assert_rating(self, question):
        self.assertEqual(question.mindmap_rating_mode, "points")
        self.assertEqual(question.mindmap_rating_budget, 7)
        self.assertFalse(question.mindmap_rating_multi)
        self.assertTrue(question.mindmap_rating_live)

    def test_duplicate_copies_rating_settings(self):
        from .transfer import duplicate_set

        self._rated_question()
        clone = duplicate_set(self.question_set, self.room)
        self._assert_rating(clone.questions.get())

    def test_export_import_roundtrip(self):
        from .transfer import export_set, import_set

        self._rated_question()
        data = export_set(self.question_set)
        self.assertEqual(data["questions"][0]["mindmap_rating_mode"], "points")
        self._assert_rating(import_set(self.room, data).questions.get())

    def test_import_sanitises_foreign_rating_settings(self):
        from .transfer import import_set

        imported = import_set(self.room, {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Fremd", "en": ""},
            "questions": [{
                "kind": "mindmap",
                "text": {"de": "<p>Q</p>", "en": ""},
                "mindmap_rating_mode": "stars",
                "mindmap_rating_budget": 999,
            }],
        })
        question = imported.questions.get()
        self.assertEqual(question.mindmap_rating_mode, "")
        self.assertEqual(question.mindmap_rating_budget, 5)
        self.assertTrue(question.mindmap_rating_multi)
        self.assertFalse(question.mindmap_rating_live)


    def _with_rating(self, phase):
        from live.models import MindmapRating

        question = self._rated_question()
        run = Run.objects.create(question_set=self.question_set, phase=phase,
                                 active_question=question)
        node = MindmapNode.objects.create(run=run, question=question, text="A", text_key="a")
        MindmapRating.objects.create(
            node=node, token=ParticipantToken.objects.create(room=self.room), value=1
        )
        return question

    def test_mode_locked_while_active_run_has_ratings(self):
        question = self._with_rating(Run.Phase.OPEN)
        response = self.client.patch(
            f"/api/questions/{question.pk}/", {"mindmap_rating_mode": "updown"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("mindmap_rating_mode", response.json())
        question.refresh_from_db()
        self.assertEqual(question.mindmap_rating_mode, "points")
        # Unchanged mode and other settings stay editable.
        response = self.client.patch(
            f"/api/questions/{question.pk}/",
            {"mindmap_rating_mode": "points", "mindmap_rating_budget": 9},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_mode_editable_when_ratings_only_in_finished_runs(self):
        question = self._with_rating(Run.Phase.FINISHED)
        response = self.client.patch(
            f"/api/questions/{question.pk}/", {"mindmap_rating_mode": ""},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_mode_locked_while_running_run_is_rating_without_ratings(self):
        # Same rule as the matrix: the rating stage alone locks the mode, so
        # participant devices cannot switch mid-rating (drift D4).
        from live.models import MindmapPhase

        question = self._rated_question()
        run = Run.objects.create(question_set=self.question_set, phase=Run.Phase.OPEN,
                                 active_question=question)
        MindmapPhase.objects.create(run=run, question=question,
                                    stage=MindmapPhase.Stage.RATE)
        response = self.client.patch(
            f"/api/questions/{question.pk}/", {"mindmap_rating_mode": "updown"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["mindmap_rating_mode"],
            ["The rating mode cannot be changed while a running session is rating."],
        )
        question.refresh_from_db()
        self.assertEqual(question.mindmap_rating_mode, "points")
        # A finished run's rating stage does not lock.
        run.phase = Run.Phase.FINISHED
        run.save()
        response = self.client.patch(
            f"/api/questions/{question.pk}/", {"mindmap_rating_mode": "updown"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)


class MatrixRatingSettingsTests(ApiTestCase):
    """Matrix rating phase (Task 1): the four authoring settings."""

    AXES: ClassVar = MatrixAuthoringTests.AXES

    def setUp(self):
        super().setUp()
        self.question_set = QuestionSet.objects.create(room=self.room, title_de="Live")

    def _create(self, **overrides):
        payload = {
            "question_set": self.question_set.pk,
            "kind": "matrix",
            "text": {"de": "<p>Q?</p>", "en": ""},
            "options": [],
            **self.AXES,
        }
        payload.update(overrides)
        return self.client.post("/api/questions/", payload, content_type="application/json")

    def test_defaults(self):
        data = self._create().json()
        self.assertEqual(data["matrix_rating_mode"], "")
        self.assertEqual(data["matrix_rating_budget"], 5)
        self.assertTrue(data["matrix_rating_multi"])
        self.assertFalse(data["matrix_rating_live"])

    def test_settings_saved(self):
        response = self._create(
            matrix_rating_mode="updown", matrix_rating_budget=12,
            matrix_rating_multi=False, matrix_rating_live=True,
        )
        self.assertEqual(response.status_code, 201, response.content)
        question = Question.objects.get(pk=response.json()["id"])
        self.assertEqual(question.matrix_rating_mode, "updown")
        self.assertEqual(question.matrix_rating_budget, 12)
        self.assertFalse(question.matrix_rating_multi)
        self.assertTrue(question.matrix_rating_live)

    def test_mode_choices_and_budget_range(self):
        for ok in ("", "points", "updown"):
            self.assertEqual(self._create(matrix_rating_mode=ok).status_code, 201, ok)
        response = self._create(matrix_rating_mode="stars")
        self.assertEqual(response.status_code, 400)
        self.assertIn("matrix_rating_mode", response.json())
        for bad in (0, 51, -1):
            response = self._create(matrix_rating_budget=bad)
            self.assertEqual(response.status_code, 400, bad)
            self.assertIn("matrix_rating_budget", response.json())
        for ok in (1, 50):
            self.assertEqual(self._create(matrix_rating_budget=ok).status_code, 201, ok)

    def test_other_kinds_normalise_to_defaults(self):
        response = self.client.post("/api/questions/", {
            "question_set": self.question_set.pk, "kind": "mindmap",
            "text": {"de": "<p>Q?</p>", "en": ""}, "options": [],
            "matrix_rating_mode": "points", "matrix_rating_budget": 9,
            "matrix_rating_multi": False, "matrix_rating_live": True,
        }, content_type="application/json")
        self.assertEqual(response.status_code, 201, response.content)
        question = Question.objects.get(pk=response.json()["id"])
        self.assertEqual(question.matrix_rating_mode, "")
        self.assertEqual(question.matrix_rating_budget, 5)
        self.assertTrue(question.matrix_rating_multi)
        self.assertFalse(question.matrix_rating_live)

    def _rated_question(self):
        return Question.objects.create(
            question_set=self.question_set, kind="matrix", text_de="<p>Q</p>",
            matrix_x_from_de="a", matrix_x_to_de="b", matrix_y_from_de="c", matrix_y_to_de="d",
            matrix_rating_mode="points", matrix_rating_budget=7,
            matrix_rating_multi=False, matrix_rating_live=True,
        )

    def _assert_rating(self, question):
        self.assertEqual(question.matrix_rating_mode, "points")
        self.assertEqual(question.matrix_rating_budget, 7)
        self.assertFalse(question.matrix_rating_multi)
        self.assertTrue(question.matrix_rating_live)

    def test_duplicate_copies_rating_settings(self):
        from .transfer import duplicate_set

        self._rated_question()
        clone = duplicate_set(self.question_set, self.room)
        self._assert_rating(clone.questions.get())

    def test_export_import_roundtrip(self):
        from .transfer import export_set, import_set

        self._rated_question()
        data = export_set(self.question_set)
        self.assertEqual(data["questions"][0]["matrix_rating_mode"], "points")
        self._assert_rating(import_set(self.room, data).questions.get())

    def test_import_sanitises_foreign_rating_settings(self):
        from .transfer import import_set

        imported = import_set(self.room, {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Fremd", "en": ""},
            "questions": [{
                "kind": "matrix",
                "text": {"de": "<p>Q</p>", "en": ""},
                "matrix_rating_mode": "stars",
                "matrix_rating_budget": 999,
            }],
        })
        question = imported.questions.get()
        self.assertEqual(question.matrix_rating_mode, "")
        self.assertEqual(question.matrix_rating_budget, 5)
        self.assertTrue(question.matrix_rating_multi)
        self.assertFalse(question.matrix_rating_live)

    def test_import_resets_matrix_rating_for_other_kinds(self):
        from .transfer import import_set

        imported = import_set(self.room, {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Fremd", "en": ""},
            "questions": [{
                "kind": "mindmap",
                "text": {"de": "<p>Q</p>", "en": ""},
                "matrix_rating_mode": "points",
                "matrix_rating_budget": 9,
                "matrix_rating_multi": False,
                "matrix_rating_live": True,
            }],
        })
        question = imported.questions.get()
        self.assertEqual(question.matrix_rating_mode, "")
        self.assertEqual(question.matrix_rating_budget, 5)
        self.assertTrue(question.matrix_rating_multi)
        self.assertFalse(question.matrix_rating_live)

    def _with_run(self, phase, stage=None, rating=False):
        from live.models import MatrixCard, MatrixPhase, MatrixRating

        question = self._rated_question()
        run = Run.objects.create(question_set=self.question_set, phase=phase,
                                 active_question=question)
        if stage:
            MatrixPhase.objects.create(run=run, question=question, stage=stage)
        if rating:
            card = MatrixCard.objects.create(
                run=run, question=question, title="A", zone="q1", x=0.5, y=0.5, teacher=True
            )
            MatrixRating.objects.create(
                card=card, token=ParticipantToken.objects.create(room=self.room), value=1
            )
        return question

    def _patch_mode(self, question, mode):
        return self.client.patch(
            f"/api/questions/{question.pk}/", {"matrix_rating_mode": mode},
            content_type="application/json",
        )

    def test_mode_locked_while_running_run_is_rating(self):
        question = self._with_run(Run.Phase.OPEN, stage="rate")
        response = self._patch_mode(question, "updown")
        self.assertEqual(response.status_code, 400)
        self.assertIn("matrix_rating_mode", response.json())
        question.refresh_from_db()
        self.assertEqual(question.matrix_rating_mode, "points")
        response = self.client.patch(
            f"/api/questions/{question.pk}/",
            {"matrix_rating_mode": "points", "matrix_rating_budget": 9},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_mode_locked_while_running_run_has_ratings(self):
        question = self._with_run(Run.Phase.OPEN, rating=True)
        self.assertEqual(self._patch_mode(question, "").status_code, 400)

    def test_mode_editable_when_only_finished_runs_or_collecting(self):
        question = self._with_run(Run.Phase.FINISHED, stage="rate", rating=True)
        self.assertEqual(self._patch_mode(question, "").status_code, 200)
        question = self._with_run(Run.Phase.OPEN, stage="collect")
        self.assertEqual(self._patch_mode(question, "").status_code, 200)


class MindmapSeedHelperTests(SimpleTestCase):
    def test_normalisation_nfkc_and_control_characters(self):
        from .mindmap import normalize_text, text_key

        self.assertEqual(normalize_text("Ab\x00c\u200b d\tef\n"), "Abc d ef")
        self.assertEqual(normalize_text("\u200b\u200d\x00"), "")
        self.assertEqual(text_key("Cafe\u0301"), text_key("Café"))

    def test_text_key_fits_its_column(self):
        from .mindmap import MINDMAP_TEXT_MAX, text_key

        self.assertEqual(len(text_key("ß" * 60)), MINDMAP_TEXT_MAX)

    def test_seed_text_and_description_normalised(self):
        from .mindmap import SeedError, clean_seed

        seed = clean_seed(
            [{"text": "Wi\x00nd", "description": "Ro\u200btoren\x00 \n x", "children": []}], 3
        )
        self.assertEqual(seed[0]["text"], {"de": "Wind", "en": ""})
        self.assertEqual(seed[0]["description"], {"de": "Rotoren x", "en": ""})
        with self.assertRaises(SeedError):
            clean_seed([{"text": "\u200b\x00", "children": []}], 3)

    def test_seed_maps_normalised_per_language(self):
        from .mindmap import SeedError, clean_seed

        seed = clean_seed(
            [{"text": {"de": "Wi\x00nd", "en": " Wi  nd\u200b ", "fr": "dropped"},
              "description": {"en": "x" * 250}, "children": []}],
            3, strict=False,
        )
        self.assertEqual(seed[0]["text"], {"de": "Wind", "en": "Wi nd"})
        self.assertEqual(seed[0]["description"], {"de": "", "en": "x" * 200})
        with self.assertRaises(SeedError):
            clean_seed([{"text": {"de": "a", "en": "x" * 61}}], 3)
        with self.assertRaises(SeedError):
            clean_seed([{"text": {"en": "only English"}}], 3)
        # Lenient: an English-only term is promoted, a fully empty one dropped.
        self.assertEqual(
            [n["text"] for n in clean_seed(
                [{"text": {"en": "Sun"}}, {"text": {"de": "", "en": ""}}], 3, strict=False
            )],
            [{"de": "Sun", "en": "Sun"}],
        )

    def test_text_key_merges_case_and_whitespace(self):
        from .mindmap import text_key

        self.assertEqual(text_key("  Klima   Schutz "), text_key("klima schutz"))


class MindmapAiSettingsTests(ApiTestCase):
    """Mindmap AI optimisation (stage 3): the four question settings and the
    AI switch (``wordcloud_ai_enabled``) on mindmap questions."""

    def setUp(self):
        super().setUp()
        self.question_set = QuestionSet.objects.create(room=self.room, title_de="Live")

    def _create(self, **overrides):
        payload = {
            "question_set": self.question_set.pk,
            "kind": "mindmap",
            "text": {"de": "<p>Q?</p>", "en": ""},
            "options": [],
        }
        payload.update(overrides)
        return self.client.post("/api/questions/", payload, content_type="application/json")

    def test_defaults(self):
        data = self._create().json()
        self.assertTrue(data["mindmap_ai_merge"])
        self.assertTrue(data["mindmap_ai_translate"])
        self.assertEqual(data["mindmap_ai_target_lang"], "")
        self.assertTrue(data["mindmap_ai_restructure"])
        self.assertFalse(data["wordcloud_ai_enabled"])

    def test_settings_saved_incl_ai_switch(self):
        response = self._create(
            wordcloud_ai_enabled=True, mindmap_ai_merge=False, mindmap_ai_translate=False,
            mindmap_ai_target_lang="en", mindmap_ai_restructure=False,
        )
        self.assertEqual(response.status_code, 201, response.content)
        question = Question.objects.get(pk=response.json()["id"])
        self.assertTrue(question.wordcloud_ai_enabled)
        self.assertFalse(question.mindmap_ai_merge)
        self.assertFalse(question.mindmap_ai_translate)
        self.assertEqual(question.mindmap_ai_target_lang, "en")
        self.assertFalse(question.mindmap_ai_restructure)

    def test_target_lang_choices(self):
        for ok in ("", "de", "en"):
            self.assertEqual(self._create(mindmap_ai_target_lang=ok).status_code, 201, ok)
        response = self._create(mindmap_ai_target_lang="fr")
        self.assertEqual(response.status_code, 400)
        self.assertIn("mindmap_ai_target_lang", response.json())

    def _ai_question(self):
        return Question.objects.create(
            question_set=self.question_set, kind="mindmap", text_de="<p>Q</p>",
            wordcloud_ai_enabled=True, mindmap_ai_merge=False, mindmap_ai_translate=True,
            mindmap_ai_target_lang="en", mindmap_ai_restructure=False,
        )

    def _assert_ai(self, question):
        self.assertTrue(question.wordcloud_ai_enabled)
        self.assertFalse(question.mindmap_ai_merge)
        self.assertTrue(question.mindmap_ai_translate)
        self.assertEqual(question.mindmap_ai_target_lang, "en")
        self.assertFalse(question.mindmap_ai_restructure)

    def test_duplicate_copies_ai_settings(self):
        from .transfer import duplicate_set

        self._ai_question()
        self._assert_ai(duplicate_set(self.question_set, self.room).questions.get())

    def test_export_import_roundtrip(self):
        from .transfer import export_set, import_set

        self._ai_question()
        data = export_set(self.question_set)
        self.assertEqual(data["questions"][0]["mindmap_ai_target_lang"], "en")
        self._assert_ai(import_set(self.room, data).questions.get())

    def test_import_sanitises_and_defaults(self):
        from .transfer import import_set

        imported = import_set(self.room, {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Fremd", "en": ""},
            "questions": [{
                "kind": "mindmap",
                "text": {"de": "<p>Q</p>", "en": ""},
                "mindmap_ai_target_lang": "xx",
            }],
        })
        question = imported.questions.get()
        self.assertEqual(question.mindmap_ai_target_lang, "")
        self.assertTrue(question.mindmap_ai_merge)
        self.assertTrue(question.mindmap_ai_translate)
        self.assertTrue(question.mindmap_ai_restructure)


class QuestionFieldListGuardTests(ApiTestCase):
    """M5: the transfer field lists cannot silently lose a question field —
    every content field is exported and read back on import, and every
    kind-specific model field is part of ``QUESTION_CONTENT_FIELDS``."""

    # Kind-specific model fields deliberately NOT in QUESTION_CONTENT_FIELDS
    # (none today — add a name here only with a reason in a comment).
    NOT_EXPORTED: ClassVar = set()
    PATTERNS = ("matrix_", "mindmap_", "wordcloud_")

    def _full_question(self, question_set):
        from . import mindmap

        values = {
            "shuffle_options": True,
            "binary_choice": True,
            "named_vote": True,
            "max_votes": 4,
            "cumulate": True,
            "time_limit": 30,
            "allow_multiple": True,
            "wordcloud_live": False,
            "wordcloud_ai_enabled": True,
            "wordcloud_grouping": "Nach Thema",
            "wordcloud_grouping_use_solution": False,
            "wordcloud_merge_variants": False,
            "wordcloud_merge_synonyms": False,
            "wordcloud_merge_concepts": True,
            "wordcloud_max_answers": 3,
            "wordcloud_batch_submit": True,
            "reveal_answers": Question.RevealAnswers.NEVER,
            "ai_evaluate": True,
            "evaluation_hint": "Hinweis",
            "evaluation_categories": ["gut", "mittel", "schlecht"],
            "evaluation_chart": True,
            "model_solution": "Lösung",
            "participant_feedback": True,
            "mindmap_depth": 3,
            "mindmap_max_per_person": 4,
            "mindmap_descriptions": True,
            "mindmap_highlight_duplicates": False,
            "mindmap_seed": mindmap.clean_seed(
                [{"text": {"de": "Ast", "en": "Branch"}}], 3
            ),
            "mindmap_rating_mode": "updown",
            "mindmap_rating_budget": 9,
            "mindmap_rating_multi": False,
            "mindmap_rating_live": True,
            "mindmap_ai_merge": False,
            "mindmap_ai_translate": False,
            "mindmap_ai_target_lang": "en",
            "mindmap_ai_restructure": False,
            "matrix_edges": True,
            "matrix_descriptions": True,
            "matrix_max_per_person": 4,
            "matrix_category_mode": matrix.CATEGORY_NAMED,
            "matrix_categories": matrix.clean_categories(
                [{"key": "blue", "name": {"de": "Idee", "en": "Idea"}},
                 {"key": "red", "name": {"de": "Risiko", "en": "Risk"}}],
                matrix.CATEGORY_NAMED,
            ),
            "matrix_rating_mode": "updown",
            "matrix_rating_budget": 9,
            "matrix_rating_multi": False,
            "matrix_rating_live": True,
        }
        translated = {
            "text_de": "<p>Frage</p>", "text_en": "<p>Question</p>",
            "mindmap_root_de": "Wurzel", "mindmap_root_en": "Root",
            "matrix_x_from_de": "links", "matrix_x_from_en": "left",
            "matrix_x_to_de": "rechts", "matrix_x_to_en": "right",
            "matrix_y_from_de": "unten", "matrix_y_from_en": "bottom",
            "matrix_y_to_de": "oben", "matrix_y_to_en": "top",
        }
        question = Question.objects.create(
            question_set=question_set, kind=Question.Kind.MATRIX,
            **values, **translated,
        )
        return question, values, translated

    def test_content_fields_cover_values(self):
        from .transfer import QUESTION_CONTENT_FIELDS

        _question, values, _translated = self._full_question(
            QuestionSet.objects.create(room=self.room, title_de="Guard")
        )
        # The fixture sets every content field (so the round trip checks all)
        # to a non-default value (so a lost field cannot pass as "default on
        # both sides").
        self.assertEqual(set(values), set(QUESTION_CONTENT_FIELDS))
        for name, value in values.items():
            self.assertNotEqual(
                value, Question._meta.get_field(name).get_default(), name
            )

    def test_every_content_field_round_trips(self):
        from .transfer import (
            QUESTION_CONTENT_FIELDS,
            QUESTION_TRANSLATED_FIELDS,
            export_set,
            import_set,
        )

        source_set = QuestionSet.objects.create(room=self.room, title_de="Guard")
        source, values, translated = self._full_question(source_set)
        data = export_set(source_set)
        exported = data["questions"][0]
        for field in (*QUESTION_CONTENT_FIELDS, *QUESTION_TRANSLATED_FIELDS):
            self.assertIn(field, exported, field)
        imported = import_set(self.room, data).questions.get()
        for field in QUESTION_CONTENT_FIELDS:
            self.assertEqual(
                getattr(imported, field), getattr(source, field), field
            )
            # And it is not just the model default on both sides.
            self.assertEqual(getattr(imported, field), values[field], field)
        for column, value in translated.items():
            self.assertEqual(getattr(imported, column), value, column)

    def test_kind_specific_model_fields_are_listed(self):
        from common.i18n_fields import LANGS

        from .transfer import QUESTION_CONTENT_FIELDS, QUESTION_TRANSLATED_FIELDS

        listed = set(QUESTION_CONTENT_FIELDS) | set(QUESTION_TRANSLATED_FIELDS)
        lang_suffixes = tuple(f"_{lang}" for lang in LANGS)
        missing = []
        for field in Question._meta.get_fields():
            if not getattr(field, "concrete", False):
                continue
            name = field.name
            if not (name.startswith(self.PATTERNS) or "_rating_" in name):
                continue
            base = name
            if name.endswith(lang_suffixes) and name.rsplit("_", 1)[0] in listed:
                base = name.rsplit("_", 1)[0]
            if base not in listed and name not in self.NOT_EXPORTED:
                missing.append(name)
        self.assertEqual(missing, [])

    def test_import_clamps_wordcloud_grouping_like_serializer(self):
        # D13c: same 1000-char cap as the authoring serializer.
        from .transfer import import_set

        imported = import_set(self.room, {
            "format": "abstimmbar-set-v2",
            "title": {"de": "Fremd", "en": ""},
            "questions": [{
                "kind": "word_cloud",
                "text": {"de": "<p>Q</p>", "en": ""},
                "wordcloud_grouping": "x" * 1500,
            }],
        })
        self.assertEqual(len(imported.questions.get().wordcloud_grouping), 1000)


class CommitteeRoomKindTests(ApiTestCase):
    def _make_committee_room(self):
        room = Room.objects.create(title="Fakultätsrat", kind=Room.Kind.COMMITTEE)
        room.owners.add(self.owner)
        return room

    def _post(self, url, payload):
        return self.client.post(url, payload, content_type="application/json")

    def test_create_committee_room(self):
        response = self._post("/api/rooms/", {"title": {"de": "Rat"}, "kind": "committee"})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["kind"], "committee")

    def test_kind_defaults_to_standard(self):
        response = self._post("/api/rooms/", {"title": {"de": "Raum"}})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["kind"], "standard")

    def test_kind_is_immutable(self):
        room = self._make_committee_room()
        response = self.client.patch(
            f"/api/rooms/{room.pk}/", {"kind": "standard"}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        room.refresh_from_db()
        self.assertEqual(room.kind, "committee")

    def test_committee_room_accepts_only_meetings(self):
        room = self._make_committee_room()
        bad = self._post(
            "/api/question-sets/", {"room": room.pk, "title": "A", "type": "live_poll"}
        )
        self.assertEqual(bad.status_code, 400)
        good = self._post(
            "/api/question-sets/",
            {
                "room": room.pk, "title": "Sitzung", "type": "meeting",
                "scheduled_at": "2026-11-05T14:00:00+01:00",
            },
        )
        self.assertEqual(good.status_code, 201, good.content)
        self.assertEqual(good.json()["meeting_state"], "draft")

    def test_meeting_only_in_committee_room(self):
        response = self._post(
            "/api/question-sets/", {"room": self.room.pk, "title": "S", "type": "meeting"}
        )
        self.assertEqual(response.status_code, 400)

    def test_meeting_state_read_only(self):
        room = self._make_committee_room()
        qs = QuestionSet.objects.create(
            room=room, title="Sitzung", type=QuestionSet.SetType.MEETING
        )
        response = self.client.patch(
            f"/api/question-sets/{qs.pk}/", {"meeting_state": "ended"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        qs.refresh_from_db()
        self.assertEqual(qs.meeting_state, "draft")
        self.assertEqual(response.json()["meeting_state"], "draft")

    def test_meeting_allowed_kinds(self):
        self.assertEqual(
            set_types.allowed_kinds("meeting"),
            ("resolution", "election", "single_choice", "multiple_choice", "open_text"),
        )

    def test_duplicate_and_import_respect_room_kind(self):
        room = self._make_committee_room()
        meeting = QuestionSet.objects.create(
            room=room, title="Sitzung", type=QuestionSet.SetType.MEETING
        )
        # A meeting cannot be copied into a standard room.
        response = self._post(
            f"/api/question-sets/{meeting.pk}/duplicate/", {"room": self.room.pk}
        )
        self.assertEqual(response.status_code, 400)
        # No file import into committee rooms.
        response = self._post(
            f"/api/rooms/{room.pk}/import-set/",
            {"format": "abstimmbar-set-v2", "title": "X", "questions": []},
        )
        self.assertEqual(response.status_code, 400)

    def test_patch_cannot_move_set_across_room_kinds(self):
        committee = self._make_committee_room()
        poll = QuestionSet.objects.create(room=self.room, title="P")
        response = self.client.patch(
            f"/api/question-sets/{poll.pk}/", {"room": committee.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        meeting = QuestionSet.objects.create(
            room=committee, title="M", type=QuestionSet.SetType.MEETING
        )
        response = self.client.patch(
            f"/api/question-sets/{meeting.pk}/", {"room": self.room.pk},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        poll.refresh_from_db()
        meeting.refresh_from_db()
        self.assertEqual((poll.room, meeting.room), (self.room, committee))

    def test_duplicate_standard_set_into_committee_room_rejected(self):
        committee = self._make_committee_room()
        poll = QuestionSet.objects.create(room=self.room, title="P")
        response = self._post(
            f"/api/question-sets/{poll.pk}/duplicate/", {"room": committee.pk}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(committee.question_sets.count(), 0)

    def test_shared_copy_respects_room_kind(self):
        committee = self._make_committee_room()
        poll = QuestionSet.objects.create(room=self.room, title="P")
        poll.enable_sharing()
        response = self._post(
            f"/api/shared/{poll.share_token}/copy/", {"room": committee.pk}
        )
        self.assertEqual(response.status_code, 400)
        meeting = QuestionSet.objects.create(
            room=committee, title="M", type=QuestionSet.SetType.MEETING
        )
        meeting.enable_sharing()
        response = self._post(
            f"/api/shared/{meeting.share_token}/copy/", {"room": self.room.pk}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.room.question_sets.count(), 1)


class ResolutionKindTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        committee = Room.objects.create(title="Rat", kind=Room.Kind.COMMITTEE)
        committee.owners.add(self.owner)
        self.meeting = QuestionSet.objects.create(
            room=committee, title="Sitzung", type=QuestionSet.SetType.MEETING
        )
        self.poll = QuestionSet.objects.create(room=self.room, title="Umfrage")

    def _post_resolution(self, question_set, **extra):
        payload = {
            "question_set": question_set.pk,
            "kind": "resolution",
            "text": {"de": "Der Haushalt wird beschlossen."},
            **extra,
        }
        return self.client.post(
            "/api/questions/", payload, content_type="application/json"
        )

    def test_resolution_only_in_meetings(self):
        self.assertEqual(self._post_resolution(self.poll).status_code, 400)
        self.assertEqual(self._post_resolution(self.meeting).status_code, 201)

    def test_resolution_drops_options(self):
        response = self._post_resolution(
            self.meeting,
            options=[{"text": {"de": "A"}}, {"text": {"de": "B"}}],
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["options"], [])
        self.assertEqual(AnswerOption.objects.count(), 0)

    def test_named_vote_roundtrip(self):
        created = self._post_resolution(self.meeting).json()
        self.assertFalse(created["named_vote"])
        response = self.client.patch(
            f"/api/questions/{created['id']}/",
            {"named_vote": True},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        got = self.client.get(f"/api/questions/{created['id']}/")
        self.assertTrue(got.json()["named_vote"])


class AiProofreadTests(ApiTestCase):
    """AI proofreading of a motion text (meeting sets only, chat_json mocked)."""

    def setUp(self):
        super().setUp()
        from unittest import mock

        from django.test import override_settings
        self.mock = mock
        self.override_settings = override_settings
        self.committee = Room.objects.create(title="Rat", kind=Room.Kind.COMMITTEE)
        self.committee.owners.add(self.owner)
        self.meeting = QuestionSet.objects.create(
            room=self.committee, title="Sitzung", type=QuestionSet.SetType.MEETING
        )
        self.url = f"/api/question-sets/{self.meeting.pk}/ai-proofread/"

    def _post(self, body, url=None):
        return self.client.post(
            url or self.url, body, content_type="application/json"
        )

    def test_disabled_503(self):
        with self.override_settings(
            AI_PROVIDER="none", AI_BASE_URL="", AI_API_KEY="", AI_MODEL=""
        ):
            r = self._post({"text": "<p>Text</p>", "language": "de"})
        self.assertEqual(r.status_code, 503)

    def test_non_meeting_set_400(self):
        plain = QuestionSet.objects.create(room=self.room, title="T")
        with self.override_settings(**AI_ON):
            r = self._post(
                {"text": "Text"}, f"/api/question-sets/{plain.pk}/ai-proofread/"
            )
        self.assertEqual(r.status_code, 400)

    def test_empty_text_400(self):
        with self.override_settings(**AI_ON):
            r = self._post({"text": "<p> </p>", "language": "de"})
        self.assertEqual(r.status_code, 400)

    def test_returns_validated_suggestions(self):
        reply = {"suggestions": [
            {"original": "Beschluss ist", "replacement": "Beschluss sind", "reason": "Kongruenz"},
            {"original": "nicht im Text", "replacement": "x", "reason": "r"},
            {"original": "Antrag", "replacement": "Antrag", "reason": "gleich"},
            {"original": "", "replacement": "x", "reason": "leer"},
            "kaputt",
        ]}
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.ai.chat_json", return_value=reply
        ):
            r = self._post({"text": "<p>Der Beschluss ist <b>gut</b>. Antrag</p>", "language": "de"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["suggestions"], [
            {"original": "Beschluss ist", "replacement": "Beschluss sind", "reason": "Kongruenz"},
        ])

    def test_drops_markup_and_unescapes_entities(self):
        reply = {"suggestions": [
            {"original": "Tisch", "replacement": "<img src=x onerror=1>", "reason": "x"},
            {"original": "Stuhl", "replacement": "Stuhl</p>", "reason": "x"},
            {"original": "Müller & Söhne", "replacement": "Müller & Söhne GmbH", "reason": "ok"},
        ]}
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.ai.chat_json", return_value=reply
        ) as chat:
            r = self._post({"text": "<p>Tisch Stuhl Müller &amp; Söhne</p>", "language": "de"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([s["original"] for s in r.json()["suggestions"]], ["Müller & Söhne"])
        self.assertIn("Müller & Söhne", chat.call_args[0][1])
        self.assertNotIn("&amp;", chat.call_args[0][1])

    def test_paragraphs_are_separated_and_multiline_originals_dropped(self):
        reply = {"suggestions": [
            {"original": "A.\nB", "replacement": "A. B", "reason": "x"},
            {"original": "Zweiter", "replacement": "Zweite", "reason": "ok"},
        ]}
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.ai.chat_json", return_value=reply
        ) as chat:
            r = self._post({"text": "<p>A.</p><p>Zweiter</p><ul><li>x</li><li>y</li></ul>", "language": "de"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("A.\nZweiter\nx\ny", chat.call_args[0][1])
        self.assertEqual([s["original"] for s in r.json()["suggestions"]], ["Zweiter"])

    def test_malformed_body_400(self):
        with self.override_settings(**AI_ON):
            self.assertEqual(self._post({"text": 5, "language": "de"}).status_code, 400)
            self.assertEqual(self._post({"text": ["a"]}).status_code, 400)
            self.assertEqual(self._post(["a"]).status_code, 400)

    def test_ai_error_502(self):
        from basicbar_integrations.ai import AIError
        with self.override_settings(**AI_ON), self.mock.patch(
            "rooms.views.ai.chat_json", side_effect=AIError("boom")
        ):
            r = self._post({"text": "Text", "language": "de"})
        self.assertEqual(r.status_code, 502)

    def test_requires_set_editor(self):
        self.client.force_login(self.other)
        with self.override_settings(**AI_ON):
            r = self._post({"text": "Text", "language": "de"})
        self.assertEqual(r.status_code, 404)


class ImportQuestionsEndpointTests(ApiTestCase):
    """POST /api/question-sets/<pk>/import-questions/ (#323): verbatim import
    into a review job, no AI involved."""

    SIMPLE = "F: Hauptstadt?\n* Hannover\n- Bremen\n\nF: Warum?\n"

    def setUp(self):
        import shutil
        import tempfile

        from django.test import override_settings

        super().setUp()
        self.qs = QuestionSet.objects.create(room=self.room, title="T")
        self.url = f"/api/question-sets/{self.qs.pk}/import-questions/"
        # Imported package images are stored as uploads (#336).
        media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media_root, ignore_errors=True)
        media = override_settings(MEDIA_ROOT=media_root)
        media.enable()
        self.addCleanup(media.disable)

    @staticmethod
    def _zip(entries):
        import json as json_lib
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, data in entries.items():
                zf.writestr(name, data if isinstance(data, (bytes, str)) else json_lib.dumps(data))
        return buf.getvalue()

    def _upload(self, data, name):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return self.client.post(self.url, {"file": SimpleUploadedFile(name, data)})

    def _job(self, **fields):
        from .models import GenerationJob
        return GenerationJob.objects.create(
            question_set=fields.pop("question_set", self.qs), created_by=self.owner,
            source_text="x", **fields,
        )

    def test_pasted_simple_text_creates_done_import_job(self):
        from .models import GenerationJob
        with patch("rooms.views.generation.start_job") as start:
            r = self.client.post(self.url, {"text": self.SIMPLE}, content_type="application/json")
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        job = GenerationJob.objects.get(pk=body["job_id"])
        self.assertEqual(body, {"job_id": job.id, "format": "simple", "count": 2, "skipped": []})
        start.assert_not_called()
        self.assertEqual(job.source, "import")
        self.assertEqual(job.status, "done")
        self.assertFalse(job.reviewed)
        self.assertEqual(job.created_by, self.owner)
        self.assertEqual([d["kind"] for d in job.drafts], ["single_choice", "open_text"])
        self.assertEqual(job.target_count, 2)
        self.assertEqual(job.skipped, [])
        self.assertEqual(job.source_text, self.SIMPLE)

    def test_skipped_entries_are_reported_and_stored(self):
        r = self.client.post(self.url, {"text": self.SIMPLE + "\nF: Kaputt\n• a\n• b\n"})
        self.assertEqual(r.status_code, 201)
        expected = [{"reason": "invalid", "detail": "Zeile 7", "count": 1}]
        self.assertEqual(r.json()["skipped"], expected)
        from .models import GenerationJob
        self.assertEqual(GenerationJob.objects.get(pk=r.json()["job_id"]).skipped, expected)

    def test_gift_file(self):
        from .models import GenerationJob
        r = self._upload(b"::A:: Frage? {=ja ~nein}\n", "moodle.gift")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["format"], "gift")
        job = GenerationJob.objects.get(pk=r.json()["job_id"])
        self.assertEqual(job.source_text, "moodle.gift (gift)")

    def test_h5p_file(self):
        data = self._zip({
            "h5p.json": {"mainLibrary": "H5P.TrueFalse 1.8"},
            "content/content.json": {"question": "<p>Wasser ist nass.</p>", "correct": "true"},
        })
        r = self._upload(data, "quiz.h5p")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["format"], "h5p")
        self.assertEqual(r.json()["count"], 1)

    def test_ilias_zip(self):
        from pathlib import Path

        from .models import GenerationJob
        xml = (Path(__file__).parent / "test_fixtures" / "import" / "ilias_legacy_qti.xml").read_bytes()
        r = self._upload(self._zip({"1__0__qpl_2/1__0__qti_2.xml": xml}), "pool.zip")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["format"], "ilias")
        self.assertEqual(GenerationJob.objects.get(pk=r.json()["job_id"]).source_text, "pool.zip (ilias)")

    def test_cp1252_upload_umlauts(self):
        from .models import GenerationJob
        r = self._upload("F: Größe?\n* groß\n- klein".encode("cp1252"), "fragen.txt")
        self.assertEqual(r.status_code, 201, r.content)
        job = GenerationJob.objects.get(pk=r.json()["job_id"])
        self.assertIn("Größe", job.drafts[0]["text"])

    def test_works_with_ai_disabled(self):
        from django.test import override_settings
        with override_settings(AI_PROVIDER="none", AI_BASE_URL="", AI_API_KEY="", AI_MODEL=""):
            r = self.client.post(self.url, {"text": self.SIMPLE})
        self.assertEqual(r.status_code, 201)

    def test_empty_or_unrecognized_text_is_400(self):
        from .models import GenerationJob
        for text in ("", "   ", "nur ein Satz ohne Fragen"):
            r = self.client.post(self.url, {"text": text})
            self.assertEqual(r.status_code, 400, text)
            self.assertEqual(r.json()["detail"], "No questions found. Please check the format.")
        self.assertFalse(GenerationJob.objects.exists())

    def test_error_message_is_translated(self):
        r = self.client.post(self.url, {"text": ""}, HTTP_ACCEPT_LANGUAGE="de")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(
            r.json()["detail"], "Keine Fragen erkannt. Bitte prüfen Sie das Format."
        )

    def test_non_object_json_body_is_400(self):
        for body in ([1, 2], '"F: a"', "5", "null"):
            r = self.client.post(self.url, body, content_type="application/json")
            self.assertEqual(r.status_code, 400, body)
            self.assertEqual(r.json()["detail"], "No questions found. Please check the format.")

    def test_text_over_1_mb_is_400(self):
        text = self.SIMPLE + "x" * 1_000_000
        r = self.client.post(self.url, {"text": text}, content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"], "The text is longer than 1 MB.")
        r = self.client.post(
            self.url, {"text": text}, content_type="application/json", HTTP_ACCEPT_LANGUAGE="de"
        )
        self.assertEqual(r.json()["detail"], "Der Text ist länger als 1 MB.")

    def test_broken_zip_is_400(self):
        r = self._upload(b"PK\x03\x04kaputt", "x.zip")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"], "The file is not a readable ZIP archive.")

    def test_file_over_10_mb_is_400(self):
        with patch("rooms.views.detect.read_upload") as read:
            r = self._upload(b"x" * (10 * 1024 * 1024 + 1), "big.txt")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"], "The file is larger than 10 MB.")
        read.assert_not_called()

    def test_foreign_set_is_404(self):
        foreign_room = Room.objects.create(title="Fremd")
        foreign_room.owners.add(self.other)
        foreign = QuestionSet.objects.create(room=foreign_room, title="F")
        r = self.client.post(f"/api/question-sets/{foreign.pk}/import-questions/", {"text": self.SIMPLE})
        self.assertEqual(r.status_code, 404)

    def test_running_generation_is_409(self):
        from .models import GenerationJob
        for status_ in ("pending", "running"):
            job = self._job(status=status_)
            r = self.client.post(self.url, {"text": self.SIMPLE})
            self.assertEqual(r.status_code, 409, status_)
            self.assertEqual(
                r.json()["detail"],
                "Please wait until the running generation has finished, or cancel it.",
            )
            job.refresh_from_db()
            self.assertEqual(job.status, status_)
            self.assertEqual(GenerationJob.objects.count(), 1)
            job.delete()

    def test_older_unreviewed_jobs_of_this_set_are_dismissed(self):
        old = self._job(status="done", drafts=[{"kind": "open_text", "text": "a", "options": []}])
        other_set = QuestionSet.objects.create(room=self.room, title="Anderes")
        other = self._job(status="done", question_set=other_set)
        r = self.client.post(self.url, {"text": self.SIMPLE})
        self.assertEqual(r.status_code, 201)
        old.refresh_from_db()
        other.refresh_from_db()
        self.assertTrue(old.reviewed)
        self.assertFalse(other.reviewed)

    def test_failed_import_keeps_unreviewed_jobs(self):
        old = self._job(status="done")
        r = self.client.post(self.url, {"text": ""})
        self.assertEqual(r.status_code, 400)
        old.refresh_from_db()
        self.assertFalse(old.reviewed)

    def test_second_import_supersedes_unreviewed_first(self):
        from .models import GenerationJob
        first = self.client.post(self.url, {"text": self.SIMPLE}).json()["job_id"]
        second = self.client.post(self.url, {"text": "F: Noch eine\n"}).json()["job_id"]
        self.assertTrue(GenerationJob.objects.get(pk=first).reviewed)
        self.assertFalse(GenerationJob.objects.get(pk=second).reviewed)
        active = self.client.get(f"/api/question-sets/{self.qs.pk}/ai-generate/active/").json()
        self.assertEqual(active["id"], second)

    def test_kinds_not_allowed_in_set_are_skipped(self):
        text = "F: Reihe\n1. a\n2. b\n\nF: Offen\n"
        with patch(
            "rooms.views.set_types.allowed_kinds",
            return_value=("single_choice", "multiple_choice", "open_text"),
        ):
            r = self.client.post(self.url, {"text": text})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["count"], 1)
        self.assertEqual(
            r.json()["skipped"],
            [{"reason": "not_allowed_in_set", "detail": "ordering", "count": 1}],
        )

    def test_uses_set_type_rules(self):
        self.qs.type = QuestionSet.SetType.SELF_CHECK
        self.qs.save()
        with patch("rooms.views.set_types.allowed_kinds", wraps=set_types.allowed_kinds) as allowed:
            self.client.post(self.url, {"text": self.SIMPLE})
        allowed.assert_called_once_with(QuestionSet.SetType.SELF_CHECK)

    def test_active_generation_reports_import_source(self):
        job_id = self.client.post(self.url, {"text": self.SIMPLE}).json()["job_id"]
        data = self.client.get("/api/question-sets/active-generation/").json()
        self.assertEqual(data["id"], job_id)
        self.assertEqual(data["source"], "import")
        self.assertEqual(data["format"], "simple")
        self.assertEqual(data["set_id"], self.qs.pk)
        job = self.client.get(
            f"/api/question-sets/{self.qs.pk}/ai-generate/jobs/{job_id}/"
        ).json()
        self.assertEqual(job["format"], "simple")

    def test_import_job_supports_partial_adoption(self):
        # #292 x #323: imported questions follow the same partial take-over
        # as AI proposals — also with AI switched off.
        job_id = self.client.post(
            self.url, {"text": self.SIMPLE}, content_type="application/json"
        ).json()["job_id"]
        jobs = f"/api/question-sets/{self.qs.pk}/ai-generate/jobs/{job_id}"
        first, second = [d["text"] for d in self.client.get(f"{jobs}/").json()["drafts"]]
        r = self.client.post(
            f"{jobs}/imported/", {"texts": [first]}, content_type="application/json"
        )
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual(body["imported_count"], 1)
        self.assertEqual([d["text"] for d in body["drafts"]], [second])
        self.assertFalse(body["reviewed"])
        self.assertEqual(body["source"], "import")
        self.assertEqual(body["format"], "simple")
        self.assertEqual(body["skipped"], [])
        active = self.client.get(f"/api/question-sets/{self.qs.pk}/ai-generate/active/").json()
        self.assertEqual(active["id"], job_id)
        self.assertEqual(active["imported_count"], 1)
        r = self.client.post(
            f"{jobs}/imported/", {"texts": [second]}, content_type="application/json"
        )
        self.assertEqual(r.json()["imported_count"], 2)
        self.assertTrue(r.json()["reviewed"])

    def test_partial_adoption_with_repeated_question_text(self):
        # Imports are not deduped: two questions may share a text; taking
        # over one of them must leave the other.
        text = "F: Welche ist richtig?\n* a\n- b\n\nF: Welche ist richtig?\n* c\n- d\n"
        job_id = self.client.post(
            self.url, {"text": text}, content_type="application/json"
        ).json()["job_id"]
        jobs = f"/api/question-sets/{self.qs.pk}/ai-generate/jobs/{job_id}"
        drafts = self.client.get(f"{jobs}/").json()["drafts"]
        self.assertEqual(drafts[0]["text"], drafts[1]["text"])
        r = self.client.post(
            f"{jobs}/imported/", {"texts": [drafts[0]["text"]]}, content_type="application/json"
        )
        self.assertEqual(r.json()["imported_count"], 1)
        self.assertEqual(len(r.json()["drafts"]), 1)
        self.assertFalse(r.json()["reviewed"])

    def test_nul_and_surrogates_never_500(self):
        h5p_nul = self._zip({
            "h5p.json": '{"mainLibrary": "H5P.MultiChoice\\u0000 1.16"}',
            "content/content.json": '{"question": "<p>Q\\u0000?</p>", "answers": ['
            '{"text": "A\\u0000", "correct": true}, {"text": "B", "correct": false}]}',
        })
        h5p_surrogate = self._zip({
            "h5p.json": '{"mainLibrary": "H5P.MultiChoice 1.16"}',
            "content/content.json": '{"question": "<p>Q\\ud800?</p>", "answers": ['
            '{"text": "A\\udfff", "correct": true}, {"text": "B", "correct": false}]}',
        })
        from .models import GenerationJob
        for data in (h5p_nul, h5p_surrogate):
            r = self._upload(data, "quiz.h5p")
            self.assertEqual(r.status_code, 201, r.content)
        r = self.client.post(
            self.url, '{"text": "F: Q\\ud800\\u0000?\\n* a\\n- b"}', content_type="application/json"
        )
        self.assertEqual(r.status_code, 201, r.content)
        for job in GenerationJob.objects.all():
            self.assertNotIn("\\x00", str(job.drafts))  # repr of a NUL
            self.assertNotIn("\x00", job.source_text)

    # --- images kept from H5P packages (#336) ---------------------------------

    @staticmethod
    def _png(color="red"):
        buffer = io.BytesIO()
        Image.new("RGB", (4, 4), color).save(buffer, format="PNG")
        return buffer.getvalue()

    def _fixture(self, name):
        from pathlib import Path
        return (Path(__file__).resolve().parent / "test_fixtures" / "import" / name).read_bytes()

    def _image_h5p(self, question="<p>Welche Farbe?</p>", answers=None, image=None):
        """A MultiChoice package with a credited media image."""
        answers = answers or [{"text": "Rot", "correct": True}, {"text": "Blau", "correct": False}]
        content = {
            "question": question,
            "answers": answers,
            "media": {"type": {
                "library": "H5P.Image 1.1",
                "params": {"file": {"path": "images/a.png", "mime": "image/png"}, "alt": "A"},
                "metadata": {"license": "CC BY", "licenseVersion": "4.0",
                             "authors": [{"name": "Karen Jackson", "role": "Author"}]},
            }},
        }
        return self._zip({
            "h5p.json": {"mainLibrary": "H5P.MultiChoice"},
            "content/content.json": content,
            "content/images/a.png": self._png() if image is None else image,
        })

    def _import_job(self, data, name="quiz.h5p"):
        from .models import GenerationJob
        r = self._upload(data, name)
        self.assertEqual(r.status_code, 201, r.content)
        return r.json(), GenerationJob.objects.get(pk=r.json()["job_id"])

    def test_import_h5p_stores_image_and_credit(self):
        body, job = self._import_job(self._fixture("multichoice-image.h5p"))
        self.assertEqual(UploadedImage.objects.count(), 1)
        uploaded = UploadedImage.objects.get()
        self.assertEqual(uploaded.uploader, self.owner)
        self.assertEqual(uploaded.credit_author, "Karen Jackson")
        self.assertEqual(uploaded.credit_license, "cc-by-nd")
        self.assertEqual(uploaded.credit_title, "Rotes Quadrat")
        url = uploaded.file.url
        self.assertTrue(url.startswith("/media/question-images/"), url)
        draft = job.drafts[0]
        self.assertIn(f'src="{url}"', draft["text"])
        self.assertNotIn("/media/_import/", draft["text"])
        self.assertNotIn("image_dropped", [s["reason"] for s in body["skipped"]])
        self.assertEqual(job.skipped, body["skipped"])
        [credit] = draft["image_credits"]
        self.assertEqual(credit["src"], url)
        self.assertEqual(credit["author"], "Karen Jackson")
        self.assertEqual(credit["license_label"], "CC BY-ND 4.0")
        # The review payload carries the credits too.
        jobs = f"/api/question-sets/{self.qs.pk}/ai-generate/jobs/{job.id}/"
        self.assertEqual(self.client.get(jobs).json()["drafts"][0]["image_credits"], [credit])

    def test_import_option_image_rewritten(self):
        data = self._zip({
            "h5p.json": {"mainLibrary": "H5P.MultiChoice"},
            "content/content.json": {"question": "<p>Welche?</p>", "answers": [
                {"text": '<p><img src="images/a.png" alt="">Rot</p>', "correct": True},
                {"text": "Blau", "correct": False},
            ]},
            "content/images/a.png": self._png(),
        })
        _, job = self._import_job(data)
        uploaded = UploadedImage.objects.get()
        self.assertEqual(job.drafts[0]["options"][0]["image"], uploaded.file.url)
        # No credit given: the image is kept, no credit entry.
        self.assertNotIn("image_credits", job.drafts[0])

    def test_import_skipped_question_stores_no_image(self):
        long_answer = "x" * 501  # over OPTION_TEXT_MAX -> question skipped
        data = self._zip({
            "h5p.json": {"mainLibrary": "H5P.QuestionSet"},
            "content/content.json": {"questions": [
                {"library": "H5P.MultiChoice 1.16", "params": {
                    "question": "<p>Zu lang</p>",
                    "answers": [{"text": long_answer, "correct": True},
                                {"text": "b", "correct": False}],
                    "media": {"type": {"library": "H5P.Image 1.1", "params": {
                        "file": {"path": "images/a.png"}}}},
                }},
                {"library": "H5P.MultiChoice 1.16", "params": {
                    "question": "<p>Ohne Bild</p>",
                    "answers": [{"text": "a", "correct": True}, {"text": "b", "correct": False}],
                }},
            ]},
            "content/images/a.png": self._png(),
        })
        body, job = self._import_job(data)
        self.assertEqual(len(job.drafts), 1)
        self.assertIn("option_too_long", [s["reason"] for s in body["skipped"]])
        self.assertEqual(UploadedImage.objects.count(), 0)

    def test_import_broken_image_counts_dropped(self):
        body, job = self._import_job(self._image_h5p(image=b"not an image at all"))
        self.assertEqual(UploadedImage.objects.count(), 0)
        self.assertNotIn("<img", job.drafts[0]["text"])
        self.assertIn("Welche Farbe?", job.drafts[0]["text"])
        self.assertIn(
            {"reason": "image_dropped", "detail": "", "count": 1}, body["skipped"]
        )
        self.assertEqual(job.skipped, body["skipped"])
        self.assertNotIn("image_credits", job.drafts[0])

    def test_placeholder_outside_img_src_never_rewritten(self):
        question = (
            '<p><a href="/media/_import/1">Link</a> Text /media/_import/1</p>'
        )
        _, job = self._import_job(self._image_h5p(question=question))
        uploaded = UploadedImage.objects.get()
        text = job.drafts[0]["text"]
        # Only the media image's src becomes the real URL.
        self.assertEqual(text.count(uploaded.file.url), 1)
        self.assertIn(f'<img src="{uploaded.file.url}"', text)
        self.assertIn("Text /media/_import/1", text)

    def _materialize(self, drafts, images):
        from .question_import.core import ImportResult
        from .question_import.materialize import materialize_images
        result = ImportResult(format="h5p", drafts=drafts, images=images)
        materialize_images(result, self.owner)
        return result

    def test_materialize_strips_unresolved_and_skips_orphans(self):
        from .question_import.core import ImportImage
        drafts = [
            {"kind": "single_choice", "text": '<p><img src="/media/_import/9" alt=""></p><p>Q</p>',
             "options": [{"text": "a", "is_correct": True, "image": "/media/_import/8"},
                         {"text": "b", "is_correct": False}]},
        ]
        images = {
            "/media/_import/8": ImportImage(data=b"broken", filename="import.png"),
            "/media/_import/7": ImportImage(data=self._png(), filename="import.png"),  # orphan
        }
        result = self._materialize(drafts, images)
        self.assertEqual(result.skipped, {("image_dropped", ""): 1})  # once per draft
        self.assertEqual(result.drafts[0]["text"], "<p></p><p>Q</p>")
        self.assertEqual(result.drafts[0]["options"][0]["image"], "")
        self.assertEqual(UploadedImage.objects.count(), 0)

    def test_materialize_keeps_option_image_alt_and_clears_it_with_lost_image(self):
        from .question_import.core import ImportImage
        drafts = [{"kind": "single_choice", "text": "<p>Q</p>", "options": [
            {"text": "", "is_correct": True, "image": "/media/_import/1", "image_alt": "Ein Kreis"},
            {"text": "b", "is_correct": False, "image": "/media/_import/2", "image_alt": "Kaputt"},
        ]}]
        images = {
            "/media/_import/1": ImportImage(data=self._png(), filename="import.png"),
            "/media/_import/2": ImportImage(data=b"broken", filename="import.png"),
        }
        options = self._materialize(drafts, images).drafts[0]["options"]
        self.assertEqual(options[0]["image_alt"], "Ein Kreis")
        self.assertTrue(options[0]["image"].startswith("/media/"))
        self.assertEqual(options[1]["image"], "")
        self.assertNotIn("image_alt", options[1])

    def test_materialize_stores_shared_image_once(self):
        from .question_import.core import ImportImage
        img = '<p><img src="/media/_import/1" alt="x"></p>'
        drafts = [
            {"kind": "open_text", "text": img + "<p>A</p>", "options": []},
            {"kind": "single_choice", "text": "<p>B</p>",
             "options": [{"text": "", "is_correct": True, "image": "/media/_import/1"},
                         {"text": "c", "is_correct": False}]},
        ]
        images = {"/media/_import/1": ImportImage(
            data=self._png(), filename="import.png",
            credit={"author": "Karen Jackson", "license": "cc0", "source": "javascript:x"},
        )}
        result = self._materialize(drafts, images)
        drafts = result.drafts
        self.assertEqual(result.skipped, {})
        uploaded = UploadedImage.objects.get()
        url = uploaded.file.url
        self.assertEqual(uploaded.credit_source, "")  # invalid field dropped
        self.assertEqual(drafts[0]["text"], f'<p><img src="{url}" alt="x"></p><p>A</p>')
        self.assertEqual(drafts[1]["options"][0]["image"], url)
        self.assertEqual([c["src"] for c in drafts[0]["image_credits"]], [url])
        self.assertEqual([c["src"] for c in drafts[1]["image_credits"]], [url])

    def _option_image_h5p(self, answers, question="<p>Welche?</p>", bad=b"kein Bild"):
        return self._zip({
            "h5p.json": {"mainLibrary": "H5P.MultiChoice"},
            "content/content.json": {"question": question, "answers": answers},
            "content/images/bad.png": bad,
        })

    def test_image_only_option_lost_option_removed(self):
        data = self._option_image_h5p([
            {"text": '<img src="images/bad.png" alt="">', "correct": False},
            {"text": "Rot", "correct": True},
            {"text": "Blau", "correct": False},
        ])
        body, job = self._import_job(data)
        self.assertEqual([o["text"] for o in job.drafts[0]["options"]], ["Rot", "Blau"])
        self.assertEqual(body["skipped"], [{"reason": "image_dropped", "detail": "", "count": 1}])

    def test_image_only_option_lost_question_dropped(self):
        from .models import GenerationJob
        ok = self._option_image_h5p([
            {"text": "Rot", "correct": True}, {"text": "Blau", "correct": False},
        ], question="<p>Gültig</p>")
        bad = self._option_image_h5p([
            {"text": '<img src="images/bad.png" alt="">', "correct": True},
            {"text": "Blau", "correct": False},
        ])
        # Only the broken question: nothing left -> same 400 as "none found".
        r = self._upload(bad, "quiz.h5p")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(r.json()["skipped"], [{"reason": "invalid", "detail": "", "count": 1}])
        self.assertFalse(GenerationJob.objects.exists())
        self.assertEqual(UploadedImage.objects.count(), 0)
        # Its correct answer gone with two options left: dropped as well.
        three = self._option_image_h5p([
            {"text": '<img src="images/bad.png" alt="">', "correct": True},
            {"text": "Rot", "correct": False}, {"text": "Blau", "correct": False},
        ])
        r = self._upload(three, "quiz.h5p")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(self._upload(ok, "quiz.h5p").status_code, 201)

    def test_image_only_question_text_lost_question_dropped(self):
        data = self._option_image_h5p(
            [{"text": "Rot", "correct": True}, {"text": "Blau", "correct": False}],
            question='<p><img src="images/bad.png" alt=""></p>',
        )
        r = self._upload(data, "quiz.h5p")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(r.json()["skipped"], [{"reason": "invalid", "detail": "", "count": 1}])

    def test_image_dropped_once_per_draft_across_reading_and_storing(self):
        # One image missing from the package (reading), one broken (storing).
        data = self._option_image_h5p(
            [{"text": "Rot", "correct": True}, {"text": "Blau", "correct": False}],
            question='<p><img src="images/missing.png" alt=""><img src="images/bad.png" alt="">Q</p>',
        )
        body, job = self._import_job(data)
        self.assertEqual(body["skipped"], [{"reason": "image_dropped", "detail": "", "count": 1}])
        self.assertNotIn("<img", job.drafts[0]["text"])

    def test_adopted_draft_keeps_image(self):
        _, job = self._import_job(self._fixture("multichoice-image.h5p"))
        draft = job.drafts[0]
        r = self.client.post("/api/questions/", {
            "question_set": self.qs.pk, "kind": draft["kind"], "text": draft["text"],
            "options": [{"text": o["text"], "is_correct": o["is_correct"], "image": o.get("image", "")}
                        for o in draft["options"]],
        }, content_type="application/json")
        self.assertEqual(r.status_code, 201, r.content)
        uploaded = UploadedImage.objects.get()
        credits = self.client.get(f"/api/questions/{r.json()['id']}/").json()["image_credits"]
        self.assertEqual([c["src"] for c in credits], [uploaded.file.url])
        self.assertEqual(credits[0]["author"], "Karen Jackson")
