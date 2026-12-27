import { useState, type FormEvent } from "react";
import * as Popover from "@radix-ui/react-popover";
import {
  ArrowRight, CircleHelp, Eye, EyeOff, Loader2, LockKeyhole, Monitor, Moon, Pause, Play, Sun,
} from "lucide-react";
import { api } from "@/api";
import { ParticleField } from "@/components/particle-field";
import "@/styles/login.css";

const appearances = [
  { id: "auto", label: "跟随系统", Icon: Monitor },
  { id: "light", label: "浅色模式", Icon: Sun },
  { id: "dark", label: "深色模式", Icon: Moon },
] as const;

export type Appearance = typeof appearances[number]["id"];

export function Login({ onAuthed, dark, mode, onMode }: {
  dark: boolean;
  onAuthed: () => void;
  mode: Appearance;
  onMode: (mode: Appearance) => void;
}) {
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [visible, setVisible] = useState(false);
  const [paused, setPaused] = useState(() => localStorage.getItem("elaina_particles_paused") === "1");
  const motionLabel = paused ? "播放粒子动画" : "暂停粒子动画";

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!password || busy) return;
    setBusy(true);
    setError("");
    try {
      await api("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ password }),
      });
      onAuthed();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "登录失败");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="login-page">
      <ParticleField dark={dark} paused={paused} />
      <div className="appearance-switch" role="group" aria-label="外观模式">
        <button className="motion-switch" type="button" title={motionLabel} aria-label={motionLabel}
          onClick={() => {
            setPaused(!paused);
            localStorage.setItem("elaina_particles_paused", paused ? "0" : "1");
          }}>
          {paused ? <Play size={16} /> : <Pause size={16} />}
        </button>
        {appearances.map(({ id, label, Icon }) => (
          <button key={id} type="button" aria-pressed={mode === id}
            onClick={() => onMode(id)} title={label} aria-label={label}>
            <Icon size={17} />
          </button>
        ))}
      </div>
      <section className="login-shell" aria-labelledby="login-title">
        <div className="login-brand">
          <div className="login-emblem">
            <img src="/web/favicon.png" width="66" height="66" alt="" />
          </div>
          <h1 id="login-title">ElainaBot</h1>
          <p>QQ 机器人管理面板</p>
        </div>
        <form className="login-form" onSubmit={submit}>
          <label htmlFor="admin-password">管理员密码</label>
          <div className="password-field">
            <LockKeyhole size={18} aria-hidden="true" />
            <input id="admin-password" name="password" autoFocus required autoComplete="current-password"
              type={visible ? "text" : "password"} value={password} placeholder="请输入管理员密码"
              aria-invalid={!!error} aria-describedby={error ? "login-error" : undefined}
              onChange={(event) => { setPassword(event.target.value); setError(""); }} />
            <button type="button" onClick={() => setVisible(!visible)} aria-label={visible ? "隐藏密码" : "显示密码"}>
              {visible ? <EyeOff size={18} /> : <Eye size={18} />}
            </button>
          </div>
          {error && <p id="login-error" role="alert">{error}</p>}
          <button className="login-button" type="submit" disabled={busy}>
            {busy ? <>正在验证 <Loader2 size={18} className="animate-spin" /></> : <>进入控制台 <ArrowRight size={18} /></>}
          </button>
        </form>
        <Popover.Root>
          <Popover.Trigger className="login-help"><CircleHelp size={15} />登录遇到问题？</Popover.Trigger>
          <Popover.Portal>
            <Popover.Content side="top" sideOffset={10} collisionPadding={16} className="help-panel" aria-label="登录帮助">
              请在项目目录的 <code>config/settings.yaml</code> 中查看或修改 <code>web.admin_password</code>。修改后请重启框架。
            </Popover.Content>
          </Popover.Portal>
        </Popover.Root>
      </section>
      <footer>© {new Date().getFullYear()} Elaina Core</footer>
    </main>
  );
}
