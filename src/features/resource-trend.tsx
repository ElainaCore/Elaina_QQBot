import { useEffect, useState } from "react";
import { ChartSpline } from "lucide-react";
import type { ApiData } from "@/api";
import { Card } from "@/components/ui/card";
import { formatBytes } from "@/lib/utils";

type Account = { bot_qq: string; received: number[]; sent: number[] };
type Point = { x: number; a: number; b: number; label: string };
type Sample = { time: number; cpu: number; memory: number; rx?: number; tx?: number };

export function messageActivity(data: ApiData, selected: string) {
  const accounts: Account[] = data.accounts ?? [];
  const scoped = accounts.filter(account => !selected || account.bot_qq === selected);
  const hours: string[] = data.hours?.length === 25 ? data.hours : [];
  let received = 0, sent = 0;
  const points: Point[] = hours.slice(0, -1).map((hour, index) => {
    const a = scoped.reduce((sum, account) => sum + account.received[index], 0);
    const b = scoped.reduce((sum, account) => sum + account.sent[index], 0);
    received += a;
    sent += b;
    return { x: index * 100 / (hours.length - 2), a, b, label: hour + " – " + hours[index + 1] };
  });
  return { points, received, sent, hours };
}

const modes = {
  messages: ["消息收发", "接收", "发送"],
  system: ["系统资源", "CPU", "内存"],
  network: ["网络流量", "下载", "上传"],
} as const;
type Mode = keyof typeof modes;

export function timeLabel(time: number) {
  return new Date(time).toLocaleTimeString("zh-CN", { hour12: false });
}

function scaleCount(max: number) {
  const unit = 10 ** Math.max(0, Math.floor(Math.log10(max / 4)));
  return Math.max(4, Math.ceil(max / (4 * unit)) * unit * 4);
}

// Horizontal controls keep each curve inside the range of the two real readings.
function linePath(points: Point[], key: "a" | "b", y: (value: number) => number) {
  return points.map((p, i) => {
    if (!i) return "M" + p.x + "," + y(p[key]);
    const prev = points[i - 1];
    const dx = (p.x - prev.x) * .36;
    return "C" + (prev.x + dx) + "," + y(prev[key]) + " " + (p.x - dx) + "," + y(p[key]) + " " + p.x + "," + y(p[key]);
  }).join(" ");
}

export function ResourceTrend({ info, updated, activity, error, scope }: {
  info: ApiData; updated: number; activity: ReturnType<typeof messageActivity>; error: string; scope: string;
}) {
  const [samples, setSamples] = useState<Sample[]>([]);
  const [mode, setMode] = useState<Mode>("messages");
  const [cursor, setCursor] = useState<number | null>(null);
  useEffect(() => {
    if (!updated || !Number.isFinite(info.cpu_percent) || !Number.isFinite(info.memory_percent)) return;
    const sample = {
      time: updated, cpu: info.cpu_percent, memory: info.memory_percent,
      rx: info.network_io?.rx_rate, tx: info.network_io?.tx_rate,
    };
    setSamples(prev => [...prev, sample].slice(-60));
  }, [info, updated]);

  const messages = mode === "messages";
  const network = mode === "network";
  const readings = network ? samples.filter(p => Number.isFinite(p.rx) && Number.isFinite(p.tx)) : samples;
  const start = readings[0]?.time ?? 0;
  const duration = (readings.at(-1)?.time ?? start) - start;
  const points = messages ? activity.points : readings.map(p => ({
    x: duration ? 100 * (p.time - start) / duration : 100,
    a: network ? p.rx! : p.cpu, b: network ? p.tx! : p.memory, label: timeLabel(p.time),
  }));
  const max = Math.max(0, ...points.map(p => Math.max(p.a, p.b)));
  const ceiling = messages ? scaleCount(max) : network ? 2 ** Math.ceil(Math.log2(Math.max(1024, max))) : 100;
  const valueLabel = (v: number) => messages ? v.toLocaleString() : network ? formatBytes(v) + "/s" : v + "%";
  const tickLabel = (v: number) => network ? formatBytes(v).replace(".0 ", " ") : valueLabel(v);
  const y = (v: number) => 100 - Math.min(100, Math.max(0, 100 * v / ceiling));
  const last = points.at(-1);
  const hovered = last && cursor !== null
    ? points.reduce((a,b) => Math.abs(a.x - cursor) <= Math.abs(b.x - cursor) ? a : b)
    : undefined;
  const selected = hovered ?? last;
  const fields = [
    { key: "a", color: "var(--chart-blue)", name: modes[mode][1], total: activity.received },
    { key: "b", color: "var(--chart-teal)", name: modes[mode][2], total: activity.sent },
  ] as const;
  const empty = messages && !last ? (error ? "消息统计暂不可用" : "正在获取消息统计…")
    : messages && !max ? "近 24 小时暂无消息" : !last ? "暂无采样数据" : "";
  return (
    <Card className="trend-panel">
      <header className="dash-head">
        <h2><ChartSpline />活动趋势</h2>
        <div className="trend-switch" role="group" aria-label="趋势类型">
          {(Object.keys(modes) as Mode[]).map(id => (
            <button key={id} aria-pressed={mode === id} onClick={() => {setMode(id); setCursor(null);}}>
              {modes[id][0]}
            </button>
          ))}
        </div>
      </header>
      <div className="trend-legend">
        {fields.map(({ key, color, name, total }) => (
          <span key={key}><i style={{ background: color }} />{name}
            <b>{last ? valueLabel(messages ? total : last[key]) : "—"}</b>
          </span>
        ))}
        <span className="plot-scope" title={messages ? scope : undefined}>{messages ? scope + " · 近 24 小时" : "每 10 秒采样"}</span>
      </div>
      <div className="trend-plot" data-network={network}
        onPointerMove={event => {
          const rect = event.currentTarget.getBoundingClientRect();
          setCursor((event.clientX - rect.left) / rect.width * 100);
        }}
        onPointerLeave={() => setCursor(null)}
        onPointerCancel={() => setCursor(null)}>
        {[0, 25, 50, 75, 100].map(tick => (
          <div key={tick} className="plot-line" style={{ bottom: tick + "%" }}>
            <span>{tickLabel(tick / 100 * ceiling)}</span>
          </div>
        ))}
        <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-label={modes[mode][0] + "趋势"} role="img">
          {!empty && last && fields.map(({ key, color }) => {
            const path = linePath(points, key, y);
            return (
              <g key={key}>
                <defs>
                  <linearGradient id={"trend-" + key} x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor={color} stopOpacity=".22" />
                    <stop offset="100%" stopColor={color} stopOpacity=".015" />
                  </linearGradient>
                </defs>
                {points.length > 1 ? <>
                  <path d={path + " L100,100 L0,100 Z"} fill={"url(#trend-" + key + ")"} />
                  <path d={path} fill="none" stroke={color} strokeWidth="2.4" vectorEffect="non-scaling-stroke" />
                </> : (
                  <line x1="0" x2="100" y1={y(last[key])} y2={y(last[key])} stroke={color} strokeDasharray="4 4" vectorEffect="non-scaling-stroke" />
                )}
              </g>
            );
          })}
        </svg>
        {!empty && selected && (
          <div className="plot-cursor" style={{ left: selected.x + "%" }}>
            {fields.map(({ key, color }) => <i key={key} style={{ top: y(selected[key]) + "%", background: color }} />)}
            {hovered && <div className="trend-tooltip" data-flip={selected.x > 50}>
              <b>{selected.label}</b>
              {fields.map(({ key, color, name }) => (
                <span key={key}><i style={{ background: color }} />{name}<strong>{valueLabel(selected[key])}</strong></span>
              ))}
            </div>}
          </div>
        )}
        {empty && <span className="plot-empty">{empty}</span>}
        <div className="plot-times" data-hourly={messages}>
          {messages && last ? [0,6,12,18,23].map(i => <span key={i} style={{ left: points[i].x + "%" }}>{activity.hours[i]}</span>) :
            duration > 0 && !messages ? [0, .25, .5, .75, 1].map(tick => (
              <span key={tick}>{timeLabel(start + duration * tick)}</span>
            )) : !messages && last && <><span>等待下一次采样</span><span>{timeLabel(start)}</span></>}
        </div>
      </div>
    </Card>
  );
}
