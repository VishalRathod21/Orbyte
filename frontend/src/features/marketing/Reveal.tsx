/**
 * Scroll reveal and "play when visible" for the marketing page (G2.20). No animation library:
 * an IntersectionObserver flips a data attribute and CSS (marketing.css) does the rest.
 *
 * Content is never hidden unless this code runs AND motion is allowed AND the browser can
 * observe it: with reduced motion, without IntersectionObserver or if a script fails, elements
 * keep their normal, visible style.
 */
import {
  createElement,
  useCallback,
  useLayoutEffect,
  useRef,
  type CSSProperties,
  type HTMLAttributes,
  type ReactNode,
  type RefObject,
} from "react";

export function motionAllowed(): boolean {
  if (typeof window === "undefined" || typeof IntersectionObserver !== "function") return false;
  return !(window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false);
}

/** `--mk-i` staggers siblings: each step delays the element by 70 ms (set through the CSSOM). */
export function stagger(index: number): CSSProperties {
  return { "--mk-i": index } as CSSProperties;
}

interface RevealProps extends HTMLAttributes<HTMLElement> {
  as?: "div" | "section" | "li" | "header" | "p" | "h1" | "h2";
  /** Position among siblings, for a slight stagger. */
  index?: number;
  children: ReactNode;
}

/** Fades and lifts its content into place the first time it enters the viewport. */
export function Reveal({ as = "div", index = 0, style, children, ...rest }: RevealProps) {
  const ref = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element || !motionAllowed()) return;
    element.dataset.reveal = "pending"; // before the first paint: no flash of visible content
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          element.dataset.reveal = "shown";
          observer.disconnect();
        }
      },
      { rootMargin: "0px 0px -6% 0px", threshold: 0.05 },
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  return createElement(as, { ref, style: { ...stagger(index), ...style }, ...rest }, children);
}

/**
 * Starts a CSS sequence (data-play="true") the first time the element is well inside the
 * viewport, and returns a function that plays it again. Without motion nothing is set, and the
 * element shows its final state.
 */
export function usePlayOnView(ref: RefObject<HTMLElement | null>): () => void {
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element || !motionAllowed()) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          element.dataset.play = "true";
          observer.disconnect();
        }
      },
      { threshold: 0.3 },
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, [ref]);

  return useCallback(() => {
    const element = ref.current;
    if (!element || !motionAllowed()) return;
    delete element.dataset.play;
    void element.offsetWidth; // restart the CSS animations
    element.dataset.play = "true";
  }, [ref]);
}
