import { useCallback, useEffect, useState } from "react";
import {
  Bot,
  Download,
  KeyRound,
  Loader2,
  Monitor,
  Plus,
  QrCode,
  RefreshCw,
  ShieldCheck,
  Square,
  Trash2,
} from "lucide-react";
import { api, type ApiData } from "@/api";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useAppDialog } from "@/components/ui/app-dialog";
import { useToast } from "@/components/ui/toast";
import { cn } from "@/lib/utils";

type RunnerStatus = {
  state: "missing" | "ready" | "outdated" | "invalid" | "unsupported" | "downloading";
  installed: boolean;
  message: string;
  error?: string;
  downloaded?: number;
  total?: number;
};

const RUNNER_LABELS: Record<RunnerStatus["state"], string> = {
  missing: "未安装",
  ready: "已安装",
  outdated: "待更新",
  invalid: "校验失败",
  unsupported: "平台不支持",
  downloading: "下载中",
};

const STATUS_LABELS: Record<string, string> = {
  created: "已创建",
  connecting: "连接中",
  stopped: "已停止",
  online: "在线",
  offline: "离线",
  reconnecting: "自动重连中",
  resume_pending: "待恢复",
  login_failed: "登录失败",
  waiting_scan: "等待扫码",
  confirming: "手机确认中",
  password_login: "账密登录中",
  qr_expired: "二维码已过期",
  qr_canceled: "已取消",
  captcha: "等待验证码",
  sms: "等待短信验证",
  new_device: "等待设备验证",
};

function statusVariant(status: string): "success" | "warning" | "secondary" | "destructive" {
  if (status === "online") return "success";
  if (["reconnecting", "resume_pending"].includes(status)) return "warning";
  if (["offline", "login_failed"].includes(status)) return "destructive";
  if (["waiting_scan", "confirming", "password_login", "captcha", "sms", "new_device"].includes(status)) return "warning";
  if (["qr_canceled", "qr_expired"].includes(status)) return "destructive";
  return "secondary";
}

function errorMessage(error: unknown, fallback: string) {
  if (error instanceof Error && error.message) return error.message;
  return fallback;
}

export function QLinuxPage() {
  const toast = useToast();
  const dialog = useAppDialog();
  const [accounts, setAccounts] = useState<ApiData[]>([]);
  const [sign, setSign] = useState<ApiData>({});
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [server, setServer] = useState("");
  const [runnerVersion, setRunnerVersion] = useState("");
  const [runner, setRunner] = useState<RunnerStatus | null>(null);
  const [running, setRunning] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [busy, setBusy] = useState("");
  const [qr, setQr] = useState<{ bot_id: string; png_base64: string; url: string; state?: string } | null>(null);
  const [addOpen, setAddOpen] = useState(false);
  const [pwOpen, setPwOpen] = useState(false);
  const [form, setForm] = useState({ bot_id: "" });
  const [pwForm, setPwForm] = useState({ bot_id: "", uin: "", password: "" });
  const downloading = runner?.state === "downloading";
  const canLogin = Boolean(runner?.installed && sign.configured && !loadError);
  const progress = runner?.total ? Math.min(100, Math.floor(100 * (runner.downloaded || 0) / runner.total)) : null;

  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    setLoadError("");
    try {
      const data = await api<ApiData>("/api/qlinux/accounts");
      const nextAccounts = Array.isArray(data.accounts) ? data.accounts : [];
      setAccounts(nextAccounts);
      if (!silent) {
        const waiting = nextAccounts.find((item: ApiData) => item.status === "waiting_scan");
        if (waiting) setQr({ bot_id: String(waiting.bot_id), png_base64: "", url: "" });
      }
      setSign(data.sign || {});
      setRunner(data.runner || null);
      setRunning(Boolean(data.running));
      setRunnerVersion(String(data.version || "").replace(/^v/, ""));
    } catch (error) {
      setLoadError(errorMessage(error, "QLinux 渠道未启用或加载失败"));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    const timer = window.setInterval(() => void load(true), downloading ? 1200 : 4000);
    return () => window.clearInterval(timer);
  }, [load, downloading]);

  const qrId = qr?.bot_id;
  useEffect(() => {
    if (!qrId) return;
    let cancelled = false;
    let timer: number;
    const refresh = async () => {
      try {
        const data = await api<ApiData>(`/api/qlinux/qr?bot_id=${encodeURIComponent(qrId)}`);
        if (cancelled) return;
        if (["online", "stopped", "offline", "login_failed", "qr_canceled", "qr_expired", "captcha", "sms", "new_device"].includes(data.status)) {
          setQr(null);
          await load(true);
          return;
        }
        setQr({ bot_id: qrId, png_base64: String(data.png_base64 || ""), url: String(data.url || ""), state: data.status });
        timer = window.setTimeout(refresh, data.png_base64 ? 3000 : 1200);
      } catch (error) {
        if (cancelled) return;
        setQr(null);
        toast(errorMessage(error, "二维码获取失败"), { variant: "error" });
      }
    };
    void refresh();
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [qrId, load, toast]);

  const checkSign = async () => {
    setBusy("health");
    try {
      const data = await api<ApiData>("/api/qlinux/sign/health", { method: "POST", body: "{}" });
      setSign(data.sign || {});
    } catch (error) {
      toast(errorMessage(error, "健康检查失败"), { variant: "error" });
    } finally {
      setBusy("");
    }
  };

  const action = async (path: string, body: ApiData, doneMessage: string) => {
    try {
      const data = await api<ApiData>(path, { method: "POST", body: JSON.stringify(body) });
      toast(String(data.message || doneMessage));
      return data;
    } catch (error) {
      toast(errorMessage(error, "操作失败"), { variant: "error" });
      return null;
    }
  };

  const downloadRunner = async () => {
    if (!runner || runner.installed || downloading || busy || runner.state === "unsupported") return;
    setBusy("download");
    try {
      const data = await api<ApiData>("/api/qlinux/runner/download", { method: "POST", body: "{}" });
      setRunner(data.runner);
    } catch (error) {
      toast(errorMessage(error, "协议端下载请求失败"), { variant: "error" });
    } finally {
      setBusy("");
    }
  };

  const saveServer = async (clear = false) => {
    if (!clear && !server.trim()) return;
    if (clear && !await dialog.confirm({ title: "停用签名服务", description: "会断开本机所有 QLinux 账号并保留会话。重新配置后可恢复登录。", confirmLabel: "停用", destructive: true })) return;
    setBusy("save-sign");
    try {
      await api("/api/config/visual", {
        method: "POST",
        body: JSON.stringify({ patch: { "qlinux.sign_server": clear ? "" : server.trim() } }),
      });
      setServer("");
      setSettingsOpen(false);
      setQr(null);
      toast(clear ? "签名服务已停用" : "已更换签名服务");
      await checkSign();
    } catch (error) {
      toast(errorMessage(error, "保存签名配置失败"), { variant: "error" });
    } finally {
      setBusy("");
    }
  };

  const createAccount = async () => {
    const botId = form.bot_id.trim();
    if (!canLogin || !botId || busy) return;
    setBusy("create");
    const result = await action("/api/qlinux/create", { bot_id: botId }, "账号已创建");
    setBusy("");
    if (result) {
      setAddOpen(false);
      setForm({ bot_id: "" });
      await load(true);
      await startQrLogin(botId);
    }
  };

  const startQrLogin = async (botId: string) => {
    setBusy(`qr:${botId}`);
    const result = await action("/api/qlinux/login/qr", { bot_id: botId }, "二维码生成中");
    setBusy("");
    if (result) {
      setQr((current) => result.data?.already_running && current?.bot_id === botId ? current : { bot_id: botId, png_base64: "", url: "" });
      await load(true);
    }
  };

  const passwordLogin = async () => {
    const botId = pwForm.bot_id.trim();
    const uin = Number(pwForm.uin.trim());
    if (!canLogin || busy || !botId || !uin || !pwForm.password) return;
    setBusy("pw");
    const result = await action(
      "/api/qlinux/login/password",
      { bot_id: botId, uin, password: pwForm.password },
      "登录流程已发起",
    );
    setBusy("");
    if (result) {
      setPwOpen(false);
      setPwForm({ bot_id: "", uin: "", password: "" });
      await load(true);
    }
  };

  const stopAccount = async (botId: string) => {
    setBusy(`stop:${botId}`);
    if (qr?.bot_id === botId) setQr(null);
    await action("/api/qlinux/stop", { bot_id: botId }, "账号已下线");
    setBusy("");
    await load(true);
  };

  const deleteAccount = async (botId: string) => {
    const confirmed = await dialog.confirm({
      title: "删除 QLinux 账号",
      description: `将删除 ${botId} 的本地登录数据 (keystore)，需要重新扫码登录。确定删除？`,
      confirmLabel: "删除",
      destructive: true,
    });
    if (!confirmed) return;
    setBusy(`delete:${botId}`);
    await action("/api/qlinux/delete", { bot_id: botId }, "账号已删除");
    setBusy("");
    if (qr?.bot_id === botId) setQr(null);
    await load(true);
  };

  return (
    <section className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="text-sm text-muted-foreground">
          Lagrange 协议端 (Linux 协议) · 支持 <ShieldCheck className="inline size-3.5" /> 扫码 / <KeyRound className="inline size-3.5" /> 账密登录
          {runner?.installed && <Badge className="ml-2" variant="success">v{runnerVersion} · {running ? "运行中" : "已安装"}</Badge>}
        </div>
        <div className="flex shrink-0 gap-2">
          <Button variant="outline" size="sm" onClick={() => void load()} disabled={loading}>
            <RefreshCw className={cn("size-3.5", loading && "animate-spin")} />刷新
          </Button>
          <Button size="sm" variant="outline" disabled={Boolean(busy) || !canLogin} onClick={() => setPwOpen(true)}>
            <KeyRound className="size-3.5" />账密登录
          </Button>
          <Button size="sm" onClick={() => setAddOpen(true)} disabled={Boolean(busy) || !canLogin}>
            <Plus className="size-3.5" />添加账号
          </Button>
        </div>
      </div>

      {!loadError && runner && !runner.installed && (
        <Card>
          <CardContent className="flex flex-wrap items-center justify-between gap-4 p-4">
            <div className="min-w-0 flex-1 space-y-1.5" aria-live="polite">
              <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
                Lagrange 协议端 v{runnerVersion}
                <Badge variant={runner.error ? "destructive" : "secondary"}>{runner.error ? "下载失败" : RUNNER_LABELS[runner.state]}</Badge>
              </div>
              <p className="text-xs text-muted-foreground">
                {runner.error || (runner.state === "missing"
                  ? "仅使用 Lagrange 时需要安装。框架启动不会自动下载，安装后可配置服务并登录。"
                  : runner.message)}
              </p>
              {downloading && progress !== null && (
                <div className="flex max-w-md items-center gap-2">
                  <progress className="h-1.5 min-w-0 flex-1 accent-primary" aria-label="协议端下载进度" max={100} value={progress} />
                  <span className="text-xs tabular-nums text-muted-foreground">{progress}%</span>
                </div>
              )}
            </div>
            {runner.state !== "unsupported" && (
              <Button size="sm" className="shrink-0" onClick={() => void downloadRunner()} disabled={Boolean(busy) || downloading}>
                {downloading || busy === "download" ? <Loader2 className="size-3.5 animate-spin" /> : <Download className="size-3.5" />}
                {downloading || busy === "download" ? (progress === 100 ? "校验中" : "下载中")
                  : runner.error || runner.state === "invalid" ? "重新下载" : runner.state === "outdated" ? "下载更新" : "下载协议端"}
              </Button>
            )}
          </CardContent>
        </Card>
      )}

      {!loadError && !loading && !runner && (
        <p className="text-sm text-muted-foreground">当前后端未提供协议端安装状态，请更新框架后重试。</p>
      )}

      {!loadError && sign.expected_build && (
        <Card><CardContent className="flex flex-wrap items-center justify-between gap-3 p-4">
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
              签名服务
              <Badge variant={sign.last_request_error || sign.healthy === false ? "destructive" : sign.healthy === true ? "success" : "secondary"}>
                {!sign.configured ? "待配置" : sign.last_request_error ? "近期请求失败" : sign.healthy === true ? "健康检查通过" : sign.healthy === false ? "检查失败" : "状态未知"}
              </Badge>
            </div>
            <p className="text-xs text-muted-foreground">Linux 协议构建 {sign.expected_build}{sign.version && <> · 服务版本 {sign.version}</>}。健康检查只验证服务可达性和版本。</p>
            {sign.configured && <p className="text-xs text-muted-foreground">
              {sign.last_request_at ? <>本次运行收到 {sign.responses_valid} 份格式正确的响应，{sign.requests_failed} 次请求失败。最近请求于 {new Date(sign.last_request_at * 1000).toLocaleTimeString()}。登录结果以账号状态为准。</> : "本次运行尚无签名请求。"}
            </p>}
            {sign.environment_override && <p className="text-xs text-muted-foreground">正在使用环境变量 ELAINAQQ_SIGN_SERVER 指定的地址。</p>}
            {sign.restart_pending && <p className="text-xs text-amber-600">协议端尚未切换到新配置。</p>}
            {sign.error && <p className="text-xs text-amber-600">{sign.error}</p>}
            {sign.last_request_error && <p className="text-xs text-destructive">{sign.last_request_error}</p>}
            {sign.last_interruption?.time && <p className="text-xs text-amber-600">
              上次协议端中断于 {new Date(sign.last_interruption.time * 1000).toLocaleString()}。
              {sign.last_interruption.request_error && <>中断前 5 分钟内有请求失败（{sign.last_interruption.request_error}）。</>}
            </p>}
          </div>
          <div className="flex flex-wrap gap-2">
            {!sign.environment_override && <Button size="sm" variant="outline" disabled={Boolean(busy)} onClick={() => setSettingsOpen(true)}>{sign.configured ? "更换服务" : "配置服务"}</Button>}
            <Button size="sm" variant="outline" disabled={Boolean(busy) || !sign.configured} onClick={() => void checkSign()}>
            <RefreshCw className={cn("size-3.5", busy === "health" && "animate-spin")} />检查服务
            </Button>
          </div>
        </CardContent></Card>
      )}

      {loadError && (
        <div className="rounded-lg border border-destructive/30 bg-destructive/5 px-4 py-3 text-sm text-destructive">
          {loadError}
          <p className="mt-1 text-xs text-muted-foreground">在 config/settings.yaml 中设置 qlinux.enabled: true 后重启框架</p>
        </div>
      )}

      {loading ? (
        <div className="flex items-center justify-center gap-2 py-16 text-sm text-muted-foreground">
          <Loader2 className="size-4 animate-spin" />加载账号
        </div>
      ) : accounts.length ? (
        <div className="grid gap-4 lg:grid-cols-2">
          {accounts.map((account, index) => {
            const botId = String(account.bot_id || `#${index}`);
            const status = String(account.status || "offline");
            const uin = String(account.uin || "");
            const qrActive = status === "waiting_scan" && qr?.bot_id === botId && qr.png_base64;
            return (
              <Card key={botId} className="overflow-hidden">
                <CardContent className="p-5 pt-6 sm:p-6">
                  <div className="flex min-h-12 items-center justify-between gap-3">
                    <div className="flex min-w-0 items-center gap-3">
                      <Avatar size={4}>
                        {uin ? (
                          <AvatarImage src={`https://q1.qlogo.cn/g?b=qq&nk=${uin}&s=100`} alt={botId} />
                        ) : null}
                        <AvatarFallback><Bot className="size-4" /></AvatarFallback>
                      </Avatar>
                      <div className="min-w-0">
                        <h3 className="truncate text-sm font-semibold">{botId}</h3>
                        <p className="mt-1 truncate text-xs text-muted-foreground">
                          QQ {uin || "等待登录"} · Lagrange Linux 协议
                        </p>
                      </div>
                    </div>
                    <Badge className="shrink-0" variant={statusVariant(status)}>
                      {STATUS_LABELS[status] || status}
                    </Badge>
                  </div>

                  {account.last_offline && <p className="mt-3 text-xs text-muted-foreground">
                    上次离线于 {new Date(account.last_offline * 1000).toLocaleString()} · {({ Disconnected: "网络断开", Kicked: "被踢下线", Logout: "账号登出" } as Record<string, string>)[account.offline_reason] || "原因未知"}
                  </p>}
                  {account.last_error && (
                    <div className="mt-3 rounded-md border border-destructive/25 bg-destructive/5 px-3 py-2 text-xs text-destructive">
                      {String(account.last_error)}
                    </div>
                  )}

                  {qrActive ? (
                    <div className="mt-4 flex items-center gap-3 rounded-lg border border-border/70 p-3">
                      <img
                        className="size-36 rounded-md bg-white object-contain p-2"
                        src={`data:image/png;base64,${qr.png_base64}`}
                        alt="QLinux 登录二维码"
                      />
                      <div className="min-w-0">
                        <p className="text-sm font-medium">扫码登录</p>
                        {sign.last_request_error && <p className="text-xs text-destructive">近期签名请求失败，即使能显示二维码，登录也可能失败。</p>}
                        <p className="mt-1 text-xs text-muted-foreground">手机 QQ 扫码并确认，约 2 分钟有效</p>
                        <div className="mt-2 flex gap-2">
                          {/^https?:\/\//i.test(qr.url) && (
                            <a
                              className="inline-flex items-center text-xs text-primary hover:underline"
                              href={qr.url}
                              target="_blank"
                              rel="noreferrer"
                            >
                              打开链接
                            </a>
                          )}
                        </div>
                      </div>
                    </div>
                  ) : null}

                  <div className="mt-4 flex flex-wrap gap-2">
                    <Button size="sm" disabled={!canLogin || Boolean(qrActive) || ["online", "confirming", "connecting", "reconnecting"].includes(status) || busy === `qr:${botId}`} onClick={() => void startQrLogin(botId)}>
                      <QrCode className="size-3.5" />{status === "waiting_scan" ? "查看二维码" : "扫码登录"}
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={["stopped", "offline"].includes(status) || busy === `stop:${botId}`}
                      onClick={() => void stopAccount(botId)}
                    >
                      <Square className="size-3.5" />下线
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      className="text-destructive"
                      disabled={busy === `delete:${botId}`}
                      onClick={() => void deleteAccount(botId)}
                    >
                      <Trash2 className="size-3.5" />删除
                    </Button>
                  </div>
                </CardContent>
              </Card>
            );
          })}
        </div>
      ) : !loadError && runner?.installed ? (
        <div className="rounded-lg border border-dashed border-border p-12 text-center">
          <Monitor className="mx-auto size-9 text-muted-foreground/35" />
          <h3 className="mt-4 text-sm font-medium">还没有 QLinux 账号</h3>
          <p className="mt-1 text-xs text-muted-foreground">{sign.configured ? "添加账号后可扫码登录，支持多账号。" : "请先配置签名服务，再添加账号。"}</p>
          <Button className="mt-4" size="sm" disabled={!canLogin} onClick={() => setAddOpen(true)}>
            <Plus className="size-3.5" />添加账号
          </Button>
        </div>
      ) : null}

      <Dialog open={settingsOpen} onOpenChange={(open) => { setSettingsOpen(open); if (!open) setServer(""); }}>
        <DialogContent className="max-w-md">
          <DialogTitle>更换签名服务</DialogTitle>
          <DialogDescription>
            本机网关只向此服务转发签名请求，不生成签名。请填写已获授权的服务地址。更换服务会重启协议端并尝试恢复在线账号。
          </DialogDescription>
          <label className="space-y-2 text-sm">
            <span>新服务地址</span>
            <Input type="password" autoComplete="off" placeholder="https://example.com" value={server} onChange={(event) => setServer(event.target.value)} />
          </label>
          <div className="flex justify-end gap-2">
            {sign.configured && <Button size="sm" variant="outline" className="mr-auto text-destructive" disabled={Boolean(busy)} onClick={() => void saveServer(true)}>停用服务</Button>}
            <Button size="sm" variant="outline" onClick={() => { setSettingsOpen(false); setServer(""); }}>取消</Button>
            <Button size="sm" disabled={!server.trim() || Boolean(busy)} onClick={() => void saveServer()}>保存并检查</Button>
          </div>
        </DialogContent>
      </Dialog>

      <Dialog open={addOpen} onOpenChange={setAddOpen}>
        <DialogContent className="max-w-md">
          <DialogTitle className="text-base font-semibold">添加 QLinux 账号</DialogTitle>
          <DialogDescription className="text-xs text-muted-foreground">
            账号 ID 仅用于本地标识 (字母/数字/下划线/连字符)，创建后自动弹出扫码登录
          </DialogDescription>
          <div className="space-y-3">
            <Input
              autoFocus
              placeholder="例如 my-bot-1"
              value={form.bot_id}
              onChange={(event) => setForm({ bot_id: event.target.value })}
              onKeyDown={(event) => event.key === "Enter" && void createAccount()}
            />
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="outline" size="sm" onClick={() => setAddOpen(false)}>取消</Button>
            <Button size="sm" disabled={!canLogin || !form.bot_id.trim() || busy === "create"} onClick={() => void createAccount()}>
              {busy === "create" ? <Loader2 className="size-3.5 animate-spin" /> : <Plus className="size-3.5" />}创建并扫码
            </Button>
          </div>
        </DialogContent>
      </Dialog>

      <Dialog open={pwOpen} onOpenChange={(open) => { setPwOpen(open); if (!open) setPwForm({ bot_id: "", uin: "", password: "" }); }}>
        <DialogContent className="max-w-md">
          <DialogTitle className="text-base font-semibold">账密登录</DialogTitle>
          <DialogDescription className="text-xs text-muted-foreground">
            请先创建账号并停止扫码流程。如需额外验证，请按官方 QQ 提示完成验证。
          </DialogDescription>
          <div className="space-y-3">
            <Input
              autoFocus
              placeholder="账号 ID (已创建的)"
              value={pwForm.bot_id}
              onChange={(event) => setPwForm({ ...pwForm, bot_id: event.target.value })}
            />
            <Input
              placeholder="QQ 号"
              inputMode="numeric"
              value={pwForm.uin}
              onChange={(event) => setPwForm({ ...pwForm, uin: event.target.value.replace(/\D/g, "") })}
            />
            <Input
              type="password"
              placeholder="QQ 密码"
              value={pwForm.password}
              onChange={(event) => setPwForm({ ...pwForm, password: event.target.value })}
              onKeyDown={(event) => event.key === "Enter" && void passwordLogin()}
            />
          </div>
          <div className="flex justify-end gap-2">
            <Button variant="outline" size="sm" onClick={() => setPwOpen(false)}>取消</Button>
            <Button
              size="sm"
              disabled={!canLogin || !pwForm.bot_id.trim() || !pwForm.uin || !pwForm.password || busy === "pw"}
              onClick={() => void passwordLogin()}
            >
              {busy === "pw" ? <Loader2 className="size-3.5 animate-spin" /> : <KeyRound className="size-3.5" />}开始登录
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </section>
  );
}
