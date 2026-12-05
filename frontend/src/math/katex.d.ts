// KaTeX ships types for its core API but not for the auto-render contrib.
declare module "katex/contrib/auto-render" {
  const renderMathInElement: (el: HTMLElement, options?: Record<string, unknown>) => void;
  export default renderMathInElement;
}
