import { useEffect, type RefObject } from "react";

/**
 * A row that scrolls sideways with its scrollbar hidden says where more is out of sight: ``data-more`` on the row is "left", "right",
 * "leftright" or "", and the stylesheet fades that edge. The top bar's workspaces on a phone, and its status chips at any width, ran
 * off the edge with nothing to show it (#739, #740). ``reveal`` picks the item to bring into view when ``key`` changes.
 */
export function useScrollHint(row: RefObject<HTMLElement | null>, key?: unknown, reveal?: string): void {
  useEffect(() => {
    const element = row.current;
    if (!element) return;
    if (reveal) element.querySelector<HTMLElement>(reveal)?.scrollIntoView({ block: "nearest", inline: "nearest" });
    const mark = () => {
      element.dataset.more = `${element.scrollLeft > 2 ? "left" : ""}${element.scrollLeft + element.clientWidth < element.scrollWidth - 2 ? "right" : ""}`;
    };
    mark();
    element.addEventListener("scroll", mark, { passive: true });
    const observer = new ResizeObserver(mark);
    observer.observe(element);
    for (const child of element.children) observer.observe(child);  // A chip's text changing changes what fits
    return () => { element.removeEventListener("scroll", mark); observer.disconnect(); };
  }, [row, key, reveal]);
}
