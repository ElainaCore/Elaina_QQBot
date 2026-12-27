import { useEffect, useRef } from "react";

type Star = { x: number; y: number; size: number; phase: number };

// A stable distribution prevents the star field from jumping on resize or theme changes.
function stars(count: number): Star[] {
  let seed = 137;
  const random = () => {
    seed = (seed * 16807) % 2147483647;
    return seed / 2147483647;
  };
  return Array.from({ length: count }, () => ({
    x: random(), y: random(), size: .45 + random() ** 3 * 1.65, phase: random() * Math.PI * 2,
  }));
}

function createScene(ctx: CanvasRenderingContext2D, dark: boolean) {
  const sky = stars(840);
  const { sin, cos, PI } = Math;
  const palette = dark
    ? ["#28e4fa", "#328bff", "#a89fff", "#9863ff", "#f5a3ff"]
    : ["#00a7ce", "#247afe", "#6675ef", "#8949f3", "#bd65f7"];
  let width = 1, height = 1;
  let ink: CanvasGradient;

  function resize() {
    width = ctx.canvas.clientWidth;
    height = ctx.canvas.clientHeight;
    // Bound the backing buffer on high-DPI phones and large monitors.
    const scale = Math.min(window.devicePixelRatio || 1, 2, Math.sqrt(3_200_000 / (width * height || 1)));
    ctx.canvas.width = Math.round(width * scale);
    ctx.canvas.height = Math.round(height * scale);
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    ink = ctx.createLinearGradient(0, 0, width, 0);
    palette.forEach((color, i) => ink.addColorStop(i / (palette.length - 1), color));
  }

  function sparkle(px: number, py: number, size: number) {
    const r = size * 8;
    const glow = ctx.createRadialGradient(px, py, 0, px, py, r);
    glow.addColorStop(0, dark ? "#f4fbff" : "#ffffff");
    glow.addColorStop(.1, dark ? "#afdeffad" : "#5799ff92");
    glow.addColorStop(.36, dark ? "#78aeff33" : "#6996ff35");
    glow.addColorStop(1, "#668cff00");
    ctx.fillStyle = glow;
    ctx.fillRect(px - r, py - r, 2 * r, 2 * r);
    ctx.fillStyle = dark ? "#fff" : "#506bce";
    ctx.beginPath();
    ctx.moveTo(px, py - r * .54);
    ctx.quadraticCurveTo(px, py, px + r * .4, py);
    ctx.quadraticCurveTo(px, py, px, py + r * .54);
    ctx.quadraticCurveTo(px, py, px - r * .4, py);
    ctx.quadraticCurveTo(px, py, px, py - r * .54);
    ctx.fill();
  }

  // Project rows of a folded, slowly twisting sheet. Nearer particles are larger.
  function ribbon(time: number, back: boolean, portrait: boolean, x: number, y: number) {
    const rows = back ? 21 : 38;
    const columns = Math.min(300, Math.ceil(width / (back ? 8 : 5)));
    const base = portrait ? (back ? .81 : .19) : (back ? .57 : .49);
    const spread = height * (portrait ? .105 : .22);
    const phase = time * (back ? -.21 : .28);
    ctx.fillStyle = ink;
    ctx.strokeStyle = ink;
    for (let row = 0; row < rows; row++) {
      const v = row / (rows - 1);
      const depth = cos(PI * v + phase);
      const flow = (time * (back ? -1.4 : 2.5) + v * 5) % 1;
      const thread = row % (back ? 7 : 9) === 0;
      const alpha = (back ? .33 : .72) * (.8 + .2 * depth);
      const size = (back ? 1.35 : 1.95) + depth * .45;
      if (thread) ctx.beginPath();
      ctx.globalAlpha = alpha;
      for (let i = -2; i <= columns + 2; i++) {
        const u = (i + flow) / columns;
        const angle = u * PI * (back ? 2.8 : 3.12) + phase * .45;
        const fold = sin(angle + v * 1.75 + (back ? -2.55 : -.98));
        const twist = cos(angle * 1.6 - v * 2.8 + phase + .82);
        const px = width * u;
        const py = base * height + spread * (
          fold * .82 + twist * .27 + (v - .5) * .79 + .13 * sin(phase + 14 * u + v)
        ) + (x * cos(angle) + y) * (v + .3) * 16;
        const radius = size * (.76 + .26 * twist);
        ctx.fillRect(px - radius / 2, py - radius / 2, radius, radius);
        if (thread) ctx.lineTo(px, py);
      }
      if (thread) {
        ctx.globalAlpha = back ? .11 : .2;
        ctx.lineWidth = .65;
        ctx.stroke();
      }
    }
  }

  function draw(time: number, x: number, y: number) {
    if (!width || !height) return;
    ctx.clearRect(0, 0, width, height);
    const portrait = width < 800;
    ctx.globalCompositeOperation = dark ? "lighter" : "source-over";
    ribbon(time, true, portrait, x, y);
    ribbon(time, false, portrait, x, y);
    const count = Math.min(sky.length, 95 + width * height / 1950);
    ctx.fillStyle = dark ? "#dae9ff" : ink;
    for (let i = 0; i < count; i++) {
      const star = sky[i];
      const pulse = .64 + .35 * sin(star.phase + time * .94);
      const px = star.x * width + (sin(time * .21 + star.phase) * 6 + x * 11) * star.size;
      const py = star.y * height + (cos(time * .29 + star.phase) * 9 + y * 11) * star.size;
      ctx.globalAlpha = pulse * (dark ? .9 : .64);
      if (i % 29 === 0) {
        sparkle(px, py, star.size + .85);
        ctx.fillStyle = dark ? "#dae9ff" : ink;
      } else {
        ctx.beginPath();
        ctx.arc(px, py, star.size * .74, 0, 2 * PI);
        ctx.fill();
      }
    }
    // A brief trail crosses the open sky above the form.
    const progress = (time % 9) / 1.65;
    if (progress < 1) {
      const px = width * (.42 - progress * .36);
      const py = height * (.015 + progress * .21);
      const length = Math.min(135, width * .18);
      const trail = ctx.createLinearGradient(px, py, px + length, py);
      trail.addColorStop(0, dark ? "#e1f8ff" : "#4878fe");
      trail.addColorStop(1, "#84aaff00");
      ctx.globalAlpha = sin(PI * progress) * .85;
      ctx.strokeStyle = trail;
      ctx.lineWidth = 1.35;
      ctx.beginPath();
      ctx.moveTo(px, py);
      ctx.lineTo(px + length, py - length * .21 * height / (.36 * width));
      ctx.stroke();
      sparkle(px, py, 1.5);
    }
    ctx.globalAlpha = 1;
  }
  return { resize, draw };
}

export function ParticleField({ dark, paused }: { dark: boolean; paused: boolean }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const position = useRef({ time: 0, x: 0, y: 0 });
  useEffect(() => {
    const el = canvas.current;
    const ctx = el?.getContext("2d");
    if (!el || !ctx) return;
    const scene = createScene(ctx, dark);
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
    const pos = position.current;
    let frame = 0, last = 0, targetX = pos.x, targetY = pos.y;
    function pointer(event: PointerEvent) {
      targetX = event.clientX / window.innerWidth * 2 - 1;
      targetY = event.clientY / window.innerHeight * 2 - 1;
    }
    function tick(now: number) {
      if (now - last >= 1000 / 30 - 1) {
        pos.time += Math.min(now - last, 80) / 1000;
        pos.x += (targetX - pos.x) * .075;
        pos.y += (targetY - pos.y) * .075;
        last = now;
        scene.draw(pos.time, pos.x, pos.y);
      }
      frame = requestAnimationFrame(tick);
    }
    function sync() {
      cancelAnimationFrame(frame);
      if (document.hidden || paused || reduced.matches) return;
      last = performance.now();
      frame = requestAnimationFrame(tick);
    }
    function resize() {
      scene.resize();
      scene.draw(pos.time, pos.x, pos.y);
    }
    const observer = new ResizeObserver(resize);
    observer.observe(el);
    window.addEventListener("pointermove", pointer, { passive: true });
    document.addEventListener("visibilitychange", sync);
    reduced.addEventListener("change", sync);
    sync();
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
      window.removeEventListener("pointermove", pointer);
      document.removeEventListener("visibilitychange", sync);
      reduced.removeEventListener("change", sync);
    };
  }, [dark, paused]);

  return <canvas ref={canvas} className="particle-field" aria-hidden="true" />;
}
