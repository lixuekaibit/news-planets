import { useRef } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";
import type { Planet } from "../types";

interface PlanetBottomNavProps {
  planets: Planet[];
  activeIndex: number;
  onSelect: (index: number) => void;
  onPrev: () => void;
  onNext: () => void;
}

export function PlanetBottomNav({
  planets,
  activeIndex,
  onSelect,
  onPrev,
  onNext,
}: PlanetBottomNavProps) {
  const dragStartX = useRef<number | null>(null);
  const lastWheelTs = useRef<number>(0);

  if (planets.length === 0) return null;

  const handlePointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    dragStartX.current = e.clientX;
  };

  const handlePointerUp = (e: React.PointerEvent<HTMLDivElement>) => {
    if (dragStartX.current === null) return;
    const dx = e.clientX - dragStartX.current;
    dragStartX.current = null;
    if (Math.abs(dx) > 36) {
      if (dx < 0) onNext();
      else onPrev();
    }
  };

  const handleWheel = (e: React.WheelEvent<HTMLDivElement>) => {
    const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.deltaY;
    if (Math.abs(delta) < 12) return;
    const now = Date.now();
    if (now - lastWheelTs.current < 260) return;
    lastWheelTs.current = now;
    if (delta > 0) onNext();
    else onPrev();
  };

  return (
    <nav
      aria-label="星球总导航"
      onPointerDown={handlePointerDown}
      onPointerUp={handlePointerUp}
      onWheel={handleWheel}
      className="fixed bottom-5 left-1/2 -translate-x-1/2 z-30 max-w-[94vw] select-none touch-pan-x"
    >
      <div className="planet-dock flex items-center gap-1 rounded-full px-2 py-1.5">
        <button
          type="button"
          onClick={onPrev}
          aria-label="上一颗星球"
          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-slate-300 hover:bg-white/12 hover:text-white transition cursor-pointer"
        >
          <ChevronLeft className="h-4 w-4" />
        </button>

        <div className="flex items-center gap-1 overflow-x-auto custom-scrollbar px-0.5">
          {planets.map((planet, idx) => {
            const isActive = idx === activeIndex;
            return (
              <button
                key={planet.slug}
                type="button"
                onClick={() => onSelect(idx)}
                className={`flex items-center gap-2 whitespace-nowrap rounded-full px-3.5 py-1.5 text-xs font-medium transition duration-200 cursor-pointer ${
                  isActive
                    ? "bg-white/18 text-white ring-1 ring-[#79dce8]/60 shadow-[0_0_18px_rgba(121,220,232,0.28)]"
                    : "text-slate-300/85 hover:bg-white/10 hover:text-white"
                }`}
              >
                <span
                  className="h-2 w-2 rounded-full shrink-0"
                  style={{
                    backgroundColor: isActive ? "#79dce8" : planet.color_primary,
                    boxShadow: isActive ? "0 0 10px #79dce8" : "none",
                  }}
                />
                <span>{planet.name}</span>
                <span
                  className={`rounded-full px-1.5 py-0.5 text-[10px] font-mono ${
                    isActive
                      ? "bg-[#79dce8]/20 text-[#b8f2fa]"
                      : "bg-white/8 text-slate-400"
                  }`}
                >
                  {planet.news_count}
                </span>
              </button>
            );
          })}
        </div>

        <button
          type="button"
          onClick={onNext}
          aria-label="下一颗星球"
          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-slate-300 hover:bg-white/12 hover:text-white transition cursor-pointer"
        >
          <ChevronRight className="h-4 w-4" />
        </button>
      </div>
    </nav>
  );
}
