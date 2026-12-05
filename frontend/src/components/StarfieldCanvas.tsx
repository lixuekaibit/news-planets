import { useEffect, useRef } from "react";

interface Star {
  x: number;
  y: number;
  radius: number;
  baseAlpha: number;
  twinkleAmp: number;
  twinkleSpeed: number;
  twinklePhase: number;
  vx: number;
  vy: number;
  color: string;
}

interface ShootingStar {
  x: number;
  y: number;
  vx: number;
  vy: number;
  length: number;
  age: number;
  duration: number;
}

const STAR_COUNT = 120;
const STAR_COLORS = [
  "248, 251, 255", // cool white
  "186, 224, 255", // pale blue
  "255, 226, 176", // warm gold
] as const;

function randomBetween(min: number, max: number): number {
  return min + Math.random() * (max - min);
}

function createStar(width: number, height: number): Star {
  const depth = Math.random(); // 0 = far, 1 = near
  const colorIndex =
    depth < 0.65 ? 0 : depth < 0.88 ? 1 : 2;
  const radius = 0.55 + depth * 1.25;
  const speedScale = 1.5 + depth * 4.5; // px/sec very slow parallax drift

  return {
    x: Math.random() * width,
    y: Math.random() * height,
    radius,
    baseAlpha: 0.32 + depth * 0.52,
    twinkleAmp: 0.14 + Math.random() * 0.24,
    twinkleSpeed: 0.6 + Math.random() * 1.6,
    twinklePhase: Math.random() * Math.PI * 2,
    vx: speedScale * randomBetween(0.6, 1.0),
    vy: speedScale * randomBetween(-0.25, 0.25),
    color: STAR_COLORS[colorIndex],
  };
}

function createShootingStar(width: number, height: number): ShootingStar {
  const startX = randomBetween(width * 0.12, width * 0.85);
  const startY = randomBetween(height * 0.05, height * 0.38);
  const angle = randomBetween(Math.PI * 0.68, Math.PI * 0.82); // downward-left diagonal
  const speed = randomBetween(620, 860);

  return {
    x: startX,
    y: startY,
    vx: Math.cos(angle) * speed,
    vy: Math.sin(angle) * speed,
    length: randomBetween(90, 150),
    age: 0,
    duration: randomBetween(0.8, 1.2),
  };
}

interface StarfieldCanvasProps {
  paused?: boolean;
}

export function StarfieldCanvas({ paused = false }: StarfieldCanvasProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const pausedRef = useRef(paused);
  const loopControlsRef = useRef<{
    startLoop: () => void;
    stopLoop: () => void;
  } | null>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    let width = window.innerWidth;
    let height = window.innerHeight;
    let dpr = Math.min(window.devicePixelRatio || 1, 2);

    const stars: Star[] = Array.from({ length: STAR_COUNT }, () =>
      createStar(width, height)
    );
    let shootingStar: ShootingStar | null = null;
    let nextMeteorDelay = randomBetween(6, 10);
    let meteorTimer = 0;

    let rafId = 0;
    let lastTime = performance.now();
    const motionQuery = window.matchMedia("(prefers-reduced-motion: reduce)");
    let reducedMotion = motionQuery.matches;

    const resize = () => {
      const prevW = width || 1;
      const prevH = height || 1;
      width = window.innerWidth;
      height = window.innerHeight;
      dpr = Math.min(window.devicePixelRatio || 1, 2);

      canvas.width = Math.max(1, Math.floor(width * dpr));
      canvas.height = Math.max(1, Math.floor(height * dpr));
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

      const scaleX = width / prevW;
      const scaleY = height / prevH;
      for (const s of stars) {
        s.x *= scaleX;
        s.y *= scaleY;
      }
    };

    const drawFrame = (now: number, dt: number, animate: boolean) => {
      ctx.clearRect(0, 0, width, height);

      const t = now * 0.001;
      for (const s of stars) {
        if (animate) {
          s.x += s.vx * dt;
          s.y += s.vy * dt;
          if (s.x > width + 4) s.x = -4;
          if (s.x < -4) s.x = width + 4;
          if (s.y > height + 4) s.y = -4;
          if (s.y < -4) s.y = height + 4;
        }

        const twinkle = animate
          ? Math.sin(t * s.twinkleSpeed + s.twinklePhase) * s.twinkleAmp
          : 0;
        const alpha = Math.max(0.08, Math.min(1, s.baseAlpha + twinkle));

        ctx.beginPath();
        ctx.arc(s.x, s.y, s.radius, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(${s.color}, ${alpha.toFixed(3)})`;
        ctx.fill();

        // Subtle soft halo on brighter foreground stars
        if (s.radius > 1.35) {
          ctx.beginPath();
          ctx.arc(s.x, s.y, s.radius * 2.4, 0, Math.PI * 2);
          ctx.fillStyle = `rgba(${s.color}, ${(alpha * 0.14).toFixed(3)})`;
          ctx.fill();
        }
      }

      if (!animate) return;

      if (!shootingStar) {
        meteorTimer += dt;
        if (meteorTimer >= nextMeteorDelay) {
          shootingStar = createShootingStar(width, height);
          meteorTimer = 0;
          nextMeteorDelay = randomBetween(6, 10);
        }
      } else {
        shootingStar.age += dt;
        if (shootingStar.age >= shootingStar.duration) {
          shootingStar = null;
        } else {
          shootingStar.x += shootingStar.vx * dt;
          shootingStar.y += shootingStar.vy * dt;

          const progress = shootingStar.age / shootingStar.duration;
          const fade = Math.sin(progress * Math.PI); // smooth fade-in and fade-out
          const speed = Math.hypot(shootingStar.vx, shootingStar.vy);
          const tailX =
            shootingStar.x - (shootingStar.vx / speed) * shootingStar.length;
          const tailY =
            shootingStar.y - (shootingStar.vy / speed) * shootingStar.length;

          const grad = ctx.createLinearGradient(
            shootingStar.x,
            shootingStar.y,
            tailX,
            tailY
          );
          grad.addColorStop(0, `rgba(255, 255, 255, ${(0.9 * fade).toFixed(3)})`);
          grad.addColorStop(0.35, `rgba(186, 224, 255, ${(0.45 * fade).toFixed(3)})`);
          grad.addColorStop(1, "rgba(186, 224, 255, 0)");

          ctx.save();
          ctx.strokeStyle = grad;
          ctx.lineWidth = 1.6;
          ctx.lineCap = "round";
          ctx.beginPath();
          ctx.moveTo(shootingStar.x, shootingStar.y);
          ctx.lineTo(tailX, tailY);
          ctx.stroke();
          ctx.restore();
        }
      }
    };

    const tick = (now: number) => {
      if (document.hidden || reducedMotion || pausedRef.current) {
        rafId = 0;
        return;
      }
      const dt = Math.min((now - lastTime) * 0.001, 0.05);
      lastTime = now;
      drawFrame(now, dt, true);
      rafId = requestAnimationFrame(tick);
    };

    const startLoop = () => {
      if (rafId || pausedRef.current) return;
      lastTime = performance.now();
      if (reducedMotion) {
        drawFrame(lastTime, 0, false);
        return;
      }
      if (!document.hidden) {
        rafId = requestAnimationFrame(tick);
      }
    };

    const stopLoop = () => {
      if (rafId) {
        cancelAnimationFrame(rafId);
        rafId = 0;
      }
    };

    loopControlsRef.current = { startLoop, stopLoop };

    const onResize = () => {
      resize();
      if (reducedMotion) {
        drawFrame(performance.now(), 0, false);
      }
    };

    const onVisibilityChange = () => {
      if (document.hidden) {
        stopLoop();
      } else {
        startLoop();
      }
    };

    const onMotionChange = (e: MediaQueryListEvent) => {
      reducedMotion = e.matches;
      stopLoop();
      if (reducedMotion) {
        shootingStar = null;
        drawFrame(performance.now(), 0, false);
      } else {
        startLoop();
      }
    };

    resize();
    startLoop();

    window.addEventListener("resize", onResize);
    document.addEventListener("visibilitychange", onVisibilityChange);
    motionQuery.addEventListener("change", onMotionChange);

    return () => {
      stopLoop();
      loopControlsRef.current = null;
      window.removeEventListener("resize", onResize);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      motionQuery.removeEventListener("change", onMotionChange);
    };
  }, []);

  useEffect(() => {
    pausedRef.current = paused;
    if (paused) {
      loopControlsRef.current?.stopLoop();
    } else {
      loopControlsRef.current?.startLoop();
    }
  }, [paused]);

  return <canvas ref={canvasRef} className="sky-stars-canvas" aria-hidden="true" />;
}
