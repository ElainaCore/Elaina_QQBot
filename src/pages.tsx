import { useCallback, useEffect, useRef, useState } from "react";
import {
  ArrowDownLeft, ArrowUpRight, Bot, Boxes, CheckCircle2, ChevronRight, CircleAlert, Clock3, Cpu,
  HardDrive, LayoutDashboard, MemoryStick, MessageCircle, MessagesSquare, Monitor, PackageCheck,
  Plus, RefreshCw, Server, Terminal,
} from "lucide-react";
import type { Page } from "@/App";
import { api, type ApiData } from "@/api";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { BotPortrait } from "@/components/bot-portrait";
import { Busy, Notice } from "@/features/shared";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { messageActivity, ResourceTrend, timeLabel } from "@/features/resource-trend";
import { botName, botValue, isOnline } from "@/lib/bots";
import { cn, formatBytes } from "@/lib/utils";
import "@/styles/dashboard.css";

// Keep the last successful reading visible while polling or retrying.
function useMonitor(url: string, interval = 0) {
  const [reading, setReading] = useState<{ data: ApiData; updated: number }>({ data: {}, updated: 0 });
  const [error, setError] = useState("");
  const request = useRef<AbortController | null>(null);
  const refresh = useCallback(async () => {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    try {
      const data = await api(url, { signal: controller.signal });
      if (!controller.signal.aborted) {
        setReading({ data, updated: Date.now() });
        setError("");
      }
    } catch (cause) {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "读取失败");
    } finally {
      if (request.current === controller) request.current = null;
    }
  }, [url]);

  useEffect(() => {
    void refresh();
    const timer = interval ? window.setInterval(() => { if (!document.hidden) void refresh(); }, interval) : undefined;
    return () => {
      window.clearInterval(timer);
      request.current?.abort();
      request.current = null;
    };
  }, [refresh, interval]);
  return { ...reading, refresh, error, loading: !reading.updated && !error };
}

function Uptime({ seconds }: { seconds?: number }) {
  if (seconds == null) return <>—</>;
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds / 3600) % 24;
  const minutes = Math.floor(seconds / 60) % 60;
  if (seconds < 60) return <>{seconds}<small>秒</small></>;
  return <>
    {days > 0 && <>{days}<small>天</small></>}
    {(days > 0 || hours > 0) && <>{hours}<small>时</small></>}
    {minutes}<small>分</small>
  </>;
}

function SystemResources({ info }: { info: ApiData }) {
  const disk = info.disk_info;
  const resources = [
    { label: "CPU", value: info.cpu_percent, Icon: Cpu, color: "var(--chart-blue)",
      detail: info.cpu_cores ? info.cpu_cores + " 个逻辑核心" : "—" },
    { label: "内存", value: info.memory_percent, Icon: MemoryStick, color: "var(--chart-teal)",
      detail: info.memory_total ? formatBytes(info.memory_used * 1048576) + " / " + formatBytes(info.memory_total * 1048576) : "—" },
    { label: "磁盘", value: disk?.percent, Icon: HardDrive, color: "var(--chart-violet)",
      detail: disk?.total ? formatBytes(disk.used, 0) + " / " + formatBytes(disk.total, 0) : "—" },
  ];
  return (
    <Card className="resources-panel">
      <header className="dash-head"><h2><Cpu />资源监控</h2><span>当前主机</span></header>
      <div className="resource-rings">
        {resources.map(({ label, value, Icon, color, detail }) => (
          <div key={label} className="resource">
            <div className="dash-gauge" role="meter" aria-label={label} aria-valuemin={0}
              aria-valuemax={100} aria-valuenow={value}>
              <svg viewBox="0 0 100 100" aria-hidden="true">
                <circle cx="50" cy="50" r="44" stroke="var(--muted)" />
                {!!value && <circle cx="50" cy="50" r="44" stroke={color} pathLength="100"
                  strokeDasharray="100" strokeDashoffset={100 - Math.max(0, Math.min(100, value))} />}
              </svg>
              <strong>{value == null ? "—" : <>{value}<small>%</small></>}</strong>
            </div>
            <b><Icon size={15} style={{ color }} />{label}</b>
            <span>{detail.replaceAll(".0 ", " ")}</span>
          </div>
        ))}
      </div>
      <div className="process-share">
        <span>框架占用</span>
        <span>CPU <b>{info.framework_cpu_percent == null ? "—" : info.framework_cpu_percent + "%"}</b></span>
        <span>内存 <b>{info.framework_memory_total == null ? "—" : formatBytes(info.framework_memory_total * 1048576)}</b></span>
      </div>
    </Card>
  );
}

type OverviewProps = {
  navigate: (page: Page) => void;
  bots: ApiData[];
  selectedBot: string;
  selectBot: (bot: string) => void;
  botsLoading: boolean;
  botsError: string;
  onRefreshBots: () => Promise<void>;
};

export function OverviewPage({ navigate, selectedBot, selectBot, bots, botsLoading, botsError, onRefreshBots }: OverviewProps) {
  const system = useMonitor("/api/system/info", 10000);
  const processes = useMonitor("/api/processes", 30000);
  const dependencies = useMonitor("/api/system/dependencies");
  const password = useMonitor("/api/auth/password-status");
  const messages = useMonitor("/api/message/activity", 60000);
  const [refreshing, setRefreshing] = useState(false);
  const [showPackages, setShowPackages] = useState(false);
  const refresh = async () => {
    setRefreshing(true);
    try {
      await Promise.all([system.refresh(), messages.refresh(), processes.refresh(), dependencies.refresh(), password.refresh(), onRefreshBots()]);
    } finally {
      setRefreshing(false);
    }
  };
  const info = system.data;
  const platform = info.platform === "windows" ? "Windows" : info.platform === "linux" ? "Linux" : info.platform;
  const online = bots.filter(isOnline).length;
  const processList: ApiData[] = processes.data.processes ?? [];
  const python = dependencies.data.python;
  const packages: ApiData[] = python
    ? [{ name: "Python", installed: python.version, required: python.required, status: python.status }, ...(dependencies.data.dependencies ?? [])]
    : [];
  const issues = packages.filter(p => p.status !== "ok").length;
  const openAccess = () => navigate("access");
  const selected = bots.find(bot => botValue(bot) === selectedBot);
  const scope = selected ? botName(selected) : "全部机器人";
  const activity = messageActivity(messages.data, selectedBot);
  const count = activity.points.length ? (activity.sent + activity.received).toLocaleString() : "—";
  const fallback = messages.loading ? "加载中" : "统计不可用";

  return (
    <section className="dashboard">
      <div className="workspace-heading">
        <span className="page-icon"><LayoutDashboard className="size-5" /></span>
        <h1>仪表盘</h1>
        <div className="dashboard-actions">
          <time>{system.updated ? "更新于 " + timeLabel(system.updated) : "等待更新"}</time>
          <Button variant="outline" size="sm" onClick={refresh} disabled={refreshing || system.loading} aria-label="刷新仪表盘">
            <RefreshCw className={cn("size-3.5", refreshing && "animate-spin")} /><span>刷新</span>
          </Button>
        </div>
      </div>
      {(password.data.is_default || password.data.is_weak) &&
        <div className="dash-alert" role="alert"><CircleAlert size={16} />
          <span>管理员密码为默认密码或强度不足，请修改密码后重启框架。</span>
          <button onClick={() => navigate("config")}>框架配置</button>
        </div>}
      {messages.error && messages.updated > 0 && <div className="dash-alert" role="status">消息统计未能刷新，当前显示的是 {timeLabel(messages.updated)} 的数据。</div>}
      {system.error && <div className="dash-alert" role="status">资源数据更新失败，10 秒后重试。{system.error}</div>}
      <div className="dash-metrics">
        <Card className="stat runtime-stat">
          <svg viewBox="0 0 300 126" preserveAspectRatio="none" aria-hidden="true">
            {Array.from({ length: 20 }, (_, i) => (
              <path key={i} d={"M0 " + (94 + i*2.6) + " C105 " + (180 - i*4) + " 191 " + (8 + i*8) + " 314 " + (29 - i*3)} />
            ))}
          </svg>
          <div><Clock3 size={16} />框架运行时长</div>
          <strong><Uptime seconds={info.uptime} /></strong>
          <p title={info.start_time}>{info.start_time ? <><span>启动于</span>{info.start_time}</> : platform || "—"}</p>
        </Card>
        <Card className="stat accounts-stat">
          <div>在线账号<span><Bot /></span></div>
          <strong>{botsLoading || botsError ? "—" : online}<small> / {bots.length}</small></strong>
          <p>{botsError ? "获取账号失败" : bots.length ? (online === bots.length ? "全部账号在线" : (bots.length - online) + " 个账号离线") : "等待接入账号"}</p>
          <button aria-label="管理接入账号" onClick={openAccess} />
        </Card>
        <Card className="stat messages-stat">
          <div>近 24 小时消息<span><MessagesSquare /></span></div>
          <strong title={scope}>{count}</strong>
          <p>{activity.points.length ? <>
            <ArrowDownLeft size={15} />收 {activity.received.toLocaleString()}
            <ArrowUpRight size={15} />发 {activity.sent.toLocaleString()}
          </> : fallback}</p>
          <button aria-label={"查看消息 · " + scope} onClick={() => navigate("messages")} />
        </Card>
        <Card className="stat plugins-stat">
          <div>插件处理器<span><Boxes /></span></div>
          <strong>{info.plugins_count ?? "—"}</strong>
          <p>管理插件模块 <ChevronRight size={14} /></p>
          <button aria-label="管理插件" onClick={() => navigate("plugins")} />
        </Card>
      </div>
      <div className="dash-grid">
        <ResourceTrend info={info} updated={system.updated} activity={activity} scope={scope}
          error={messages.error || (!messages.loading && !activity.points.length ? fallback : "")} />
        <SystemResources info={info} />
        <Card className="accounts-panel">
          <header className="dash-head">
            <h2><Bot />账号状态</h2>
            <button onClick={openAccess}>接入中心 <ChevronRight size={15} /></button>
          </header>
          {botsLoading ? <Busy /> : botsError ? <Notice error text={botsError} /> : bots.length ? (
            <div className="bot-rows">
              {bots.map((bot, index) => (
                <div key={botValue(bot) || index} className="bot-row">
                  <BotPortrait bot={bot} size={36} />
                  <div><b>{botName(bot)}</b><span>{bot.qq || bot.bot_qq || "等待登录"}</span></div>
                  <span>{bot.connection_type || bot.runtime_mode || (bot.channel === "embedded" ? "内置 QQ" : "OneBot")}</span>
                  <span className={cn("bot-status", isOnline(bot) && "online")}>{isOnline(bot) ? "在线" : "离线"}</span>
                  <button title="查看会话" aria-label={"查看 " + botName(bot) + " 的会话"}
                    disabled={!botValue(bot)} onClick={() => {selectBot(botValue(bot)); navigate("messages");}}>
                    <MessageCircle size={17} />
                  </button>
                </div>
              ))}
            </div>
          ) : (
            <div className="no-accounts">
              <Bot size={26} />还没有接入账号
              <Button size="sm" onClick={openAccess}><Plus className="size-4" />添加接入</Button>
            </div>
          )}
        </Card>
        <Card className="environment-panel">
          <header className="dash-head">
            <h2><Server />运行环境</h2>
            <button onClick={() => navigate("logs")}><Terminal size={15} />查看日志</button>
          </header>
          <dl className="environment-list">
            <div><dt><Monitor />操作系统</dt><dd title={info.system_version}>{info.system_version || platform || "—"}</dd></div>
            <div><dt><Cpu />处理器</dt><dd title={info.cpu_model}>{info.cpu_model || "—"}</dd></div>
            <div><dt><Boxes />受管进程</dt><dd>{processes.error ? "读取失败" : !processes.updated ? "—" : processList.filter(p => p.managed).length + " / " + processList.length}</dd></div>
            <div><dt><PackageCheck />运行依赖</dt>
              <dd><button onClick={() => setShowPackages(true)}>
                {dependencies.error ? "获取失败" : !python ? "检查中" : "Python " + python.version}
                {packages.length > 0 && (issues ? <CircleAlert className="text-destructive" /> : <CheckCircle2 className="text-success" />)}
                <ChevronRight />
              </button></dd>
            </div>
          </dl>
          <Dialog open={showPackages} onOpenChange={setShowPackages}>
            <DialogContent className="sm:max-w-md">
              <DialogTitle>运行依赖</DialogTitle>
              <DialogDescription>{!packages.length ? "Python 与框架组件" : issues ? issues + " 项依赖需要处理" : "所有依赖均已满足运行要求"}</DialogDescription>
              {dependencies.loading ? <Busy /> : dependencies.error ? <Notice error text={dependencies.error} /> :
                <ul className="dependency-versions">
                  {packages.map(p => <li key={p.name}>
                    {p.status === "ok" ? <CheckCircle2 size={16} className="text-success" /> : <CircleAlert size={16} className="text-destructive" />}
                    {p.name}<code>{p.installed || "未安装"}{p.status === "low" && " · 需 " + p.required}</code>
                  </li>)}
                </ul>}
            </DialogContent>
          </Dialog>
        </Card>
      </div>
    </section>
  );
}
