import { test, expect } from "@playwright/test";
import { hasMath, KATEX_OPTIONS, MATH_DELIMITERS } from "../src/math/detect.ts";

test.describe("math detection", () => {
  test("detects the three delimiter pairs", () => {
    expect(hasMath("\\(a^2\\)")).toBe(true);
    expect(hasMath("x $$\\sum_i i$$ y")).toBe(true);
    expect(hasMath("\\[x\\]")).toBe(true);
    expect(hasMath("<p>\\(a&lt;b\\)</p>")).toBe(true);
  });

  test("ignores plain text, single dollars and incomplete delimiters", () => {
    expect(hasMath("5 $ und 10 $")).toBe(false);
    expect(hasMath("")).toBe(false);
    expect(hasMath(null)).toBe(false);
    expect(hasMath(undefined)).toBe(false);
    expect(hasMath("\\(")).toBe(false);
    expect(hasMath("$$")).toBe(false);
    expect(hasMath("Preis: 5 \\$ und 10 \\$")).toBe(false);
  });

  test("a formula next to a stray single dollar is still detected", () => {
    expect(hasMath("\\(x\\) kostet 5 $")).toBe(true);
  });

  test("options and delimiters are fixed", () => {
    expect(KATEX_OPTIONS).toEqual({ throwOnError: false, trust: false, strict: "ignore" });
    expect(MATH_DELIMITERS).toEqual([
      { left: "$$", right: "$$", display: true },
      { left: "\\[", right: "\\]", display: true },
      { left: "\\(", right: "\\)", display: false },
    ]);
  });
});
