import http from "node:http";
import { performance } from "node:perf_hooks";

const MAX_PENDING_EVENTS = 2_000;
const MAX_PENDING_EVENT_BYTES = 32 * 1024 * 1024;
const MAX_RESPONSE_BYTES = 8 * 1024 * 1024;

function stringifyJson(value) {
  const seen = new WeakSet();
  return JSON.stringify(value, (_, item) => {
    if (typeof item === "bigint") return item.toString();
    if (item instanceof Map) return Object.fromEntries(item);
    if (item instanceof Set) return Array.from(item);
    if (item instanceof Uint8Array) return Buffer.from(item).toString("base64");
    if (item && typeof item === "object") {
      if (seen.has(item)) return undefined;
      seen.add(item);
    }
    return item;
  });
}

function controlFailure(error) {
  const message = error?.message || String(error);
  const retcode = Number(error?.retcode || 1400);
  return {
    status: "failed",
    retcode: Number.isFinite(retcode) ? retcode : 1400,
    data: null,
    message,
    wording: message,
  };
}

export class EmbeddedManagerChannel {
  constructor({ botId, managerUrl, managerToken, logger = console.error }) {
    this.botId = String(botId || "");
    this.managerToken = String(managerToken || "");
    this.managerUrl = String(managerUrl || "http://127.0.0.1:30010");
    this.logger = logger;
    this.instance = null;
    this.running = false;
    this.stopped = false;
    this.pendingRequests = new Set();
    this.pendingEvents = 0;
    this.pendingEventBytes = 0;
    this.droppedEvents = 0;
    this.nextDropWarning = 0;
    this.loopPromise = null;
    this.priorityLoopPromise = null;
    this.statusReady = Promise.resolve();
    this.onlineReported = false;
    this.priorityCommands = new Set();
    this.reportTails = new Map();
    this.statusTail = Promise.resolve();
    this.agent = new http.Agent({
      keepAlive: true,
      keepAliveMsecs: 30_000,
      maxSockets: 16,
      maxFreeSockets: 8,
    });
  }

  attach(instance) {
    this.instance = instance;
    instance.setStatusCallback((runtime) => this.reportStatus(runtime));
    instance.setOneBotEventCallback((event) => this.reportEvent(event));
    instance.setRedPacketCallback((packet) => this.reportRedPacket(packet));
  }

  start() {
    if (this.loopPromise) return this.loopPromise;
    this.stopped = false;
    this.running = true;
    this.priorityLoopPromise = this.controlLoop(
      "/api/embedded/control/priority-poll", true,
    ).finally(() => {
      this.priorityLoopPromise = null;
    });
    this.loopPromise = this.controlLoop("/api/embedded/control/poll").finally(() => {
      this.loopPromise = null;
    });
    return this.loopPromise;
  }

  stop() {
    this.running = false;
    this.stopped = true;
    for (const cancel of this.pendingRequests) cancel();
    this.agent.destroy();
  }

  request(method, apiPath, body = null, timeout = 30_000, { ready, agent = this.agent } = {}) {
    return new Promise((resolve, reject) => {
      if (this.stopped) return reject(new Error("控制通道已停止"));
      let request;
      let settled = false;
      const finish = (error, data) => {
        if (settled) return;
        settled = true;
        // 排队时取消后，前序操作仍可能持有 send 回调，立即释放消息快照。
        body = null;
        clearTimeout(timer);
        this.pendingRequests.delete(cancel);
        if (error) {
          request?.destroy();
          reject(error);
        } else {
          resolve(data);
        }
      };
      const cancel = () => finish(new Error("控制通道已停止"));
      const expire = () => finish(new Error("控制请求超时"));
      const interrupted = () => {
        if (!settled) finish(new Error("控制响应中断"));
      };
      // 覆盖同一会话排队、等待 Agent 分配连接和持续分块响应的全部时间。
      const deadline = performance.now() + timeout;
      const timer = setTimeout(expire, timeout);
      this.pendingRequests.add(cancel);

      const receive = (response) => {
        response.once("error", finish);
        response.once("aborted", interrupted);
        response.once("close", interrupted);
        if (response.statusCode === 204) {
          response.once("end", () => response.complete ? finish(null, null) : interrupted());
          response.resume();
          return;
        }
        let responseBody = "";
        let bytes = 0;
        response.setEncoding("utf8");
        response.on("data", (chunk) => {
          if (settled) return;
          bytes += Buffer.byteLength(chunk);
          if (bytes > MAX_RESPONSE_BYTES) return finish(new Error("控制响应过大"));
          responseBody += chunk;
        });
        response.once("end", () => {
          if (settled) return;
          if (!response.complete) return interrupted();
          let data;
          try {
            data = responseBody ? JSON.parse(responseBody) : {};
          } catch {
            return finish(new Error("控制响应格式错误"));
          }
          if ((response.statusCode || 500) >= 400) {
            finish(new Error(data?.error || data?.message || `HTTP ${response.statusCode}`));
          } else {
            finish(null, data);
          }
        });
      };

      const send = () => {
        if (settled) return;
        try {
          const url = new URL(apiPath, this.managerUrl);
          const headers = { "X-Elaina-Bridge-Token": this.managerToken };
          const payload = body === null || Buffer.isBuffer(body) ? body : Buffer.from(stringifyJson(body));
          if (payload !== null) {
            headers["Content-Type"] = "application/json";
            headers["Content-Length"] = payload.length;
          }
          if (performance.now() >= deadline) return expire();
          request = http.request({
            agent, hostname: url.hostname, port: url.port,
            path: `${url.pathname}${url.search}`, method, headers,
          }, receive);
          request.once("error", finish);
          request.once("close", interrupted);
          request.end(payload);
        } catch (error) {
          finish(error);
        }
      };
      if (ready) ready.then(send, finish);
      else send();
    });
  }

  queueReport(apiPath, body, label, orderingKey = "global", prerequisite = Promise.resolve()) {
    if (this.stopped) return Promise.resolve(false);
    const isEvent = body.event !== undefined;
    if (isEvent && this.pendingEvents >= MAX_PENDING_EVENTS) return this.dropEvent();
    let payload;
    try {
      // 只保留序列化快照，同时用于预算、Content-Length 和实际发送。
      payload = Buffer.from(stringifyJson(body));
    } catch (error) {
      this.logger(label, error?.message || error);
      return Promise.resolve(false);
    }
    const bytes = payload.length;
    if (isEvent) {
      if (this.pendingEventBytes + bytes > MAX_PENDING_EVENT_BYTES) return this.dropEvent();
      this.pendingEvents++;
      this.pendingEventBytes += bytes;
    }
    const key = `${apiPath}:${orderingKey}`;
    const previous = this.reportTails.get(key) || Promise.resolve();
    const current = this.request("POST", apiPath, payload, 5_000, {
      ready: Promise.allSettled([previous, prerequisite]),
      // 状态同步低频且单独保序，不能与积压的事件争用连接池。
      agent: isEvent ? this.agent : false,
    }).catch((error) => {
      if (!this.stopped) this.logger(label, error?.message || error);
      return false;
    });
    this.reportTails.set(key, current);
    const cleanup = () => {
      if (isEvent) {
        this.pendingEvents--;
        this.pendingEventBytes -= bytes;
      }
      if (this.reportTails.get(key) === current) this.reportTails.delete(key);
    };
    current.then(cleanup, cleanup);
    return current;
  }

  dropEvent() {
    this.droppedEvents++;
    const now = performance.now();
    if (now >= this.nextDropWarning) {
      this.nextDropWarning = now + 30_000;
      this.logger("[连接] 事件上报队列已满，已跳过事件数:", this.droppedEvents);
    }
    return Promise.resolve(false);
  }

  eventReportKey(event) {
    const conversation = event?.group_id || event?.target_id || event?.user_id
      || event?.peer_id || event?.notice_type || event?.post_type || "global";
    return `${event?.self_id || this.botId}:${conversation}`;
  }

  reportStatus(runtime) {
    this.statusTail = this.queueReport(
      "/api/embedded/events",
      { bot_id: this.botId, self_id: runtime.loginUin || this.botId, runtime },
      "[连接] 状态同步失败:",
      "status",
    );
    if (runtime?.status === "online" && !this.onlineReported) {
      this.onlineReported = true;
      this.statusReady = this.statusTail;
    }
    return this.statusTail;
  }

  reportEvent(event) {
    return this.queueReport(
      "/api/embedded/events",
      { bot_id: this.botId, self_id: event.self_id || this.botId, event },
      "[连接] 事件同步失败:",
      this.eventReportKey(event),
      this.statusReady,
    );
  }

  reportRedPacket(packet) {
    const selfId = this.instance?.getSelfUin() || this.botId;
    return this.request(
      "POST",
      "/api/embedded/red-packets",
      { bot_id: this.botId, self_id: selfId, red_packet: packet },
      5_000,
    ).catch((error) => {
      this.logger("[连接] 红包同步失败:", error?.message || error);
    });
  }

  async executeControlCommand(command) {
    const requestId = String(command?.request_id || "");
    if (!requestId) return;
    let result;
    try {
      if (!this.instance) throw new Error("QQ 实例未运行");
      // 旧管理器把群列表参数放在命令顶层，统一交给 OneBot 处理。
      if (command.type === "get_group_list") {
        command = { type: "action", action: "get_group_list", params: { no_cache: command.no_cache, ...command.params } };
      }
      if (command.type === "action") {
        const data = await this.instance.callOneBotAction(String(command.action || ""), command.params || {});
        result = { status: "ok", retcode: 0, data, message: "", wording: "" };
      } else if (command.type === "packet") {
        const data = await this.instance.sendNativePacket(command.packet || {});
        result = { status: "ok", retcode: 0, data, message: "", wording: "" };
      } else if (command.type === "resolve_uid") {
        const data = await this.instance.resolveUid(String(command.user_id || ""));
        result = { status: "ok", retcode: 0, data, message: "", wording: "" };
      } else if (command.type === "query_red_packet") {
        const data = await this.instance.getRedPacketDetails({ bill_no: command.bill_no });
        result = { status: "ok", retcode: 0, data, message: "", wording: "" };
      } else if (command.type === "set_poll_groups") {
        const count = this.instance.setPollGroups(command.groups);
        result = { status: "ok", retcode: 0, data: { count }, message: "", wording: "" };
      } else if (command.type === "grab_red_packet") {
        const data = await this.instance.grabRedPacket({
          bill_no: command.bill_no,
          send_password_after: command.send_password_after === true,
          ...(command.context && typeof command.context === "object" ? command.context : {}),
        });
        result = { status: "ok", retcode: 0, data, message: "", wording: "" };
      } else if (command.type === "refresh_qr") {
        result = { success: true, data: this.instance.refreshQrCode() };
      } else {
        throw new Error("不支持的控制命令");
      }
    } catch (error) {
      result = controlFailure(error);
    }
    await this.request("POST", "/api/embedded/control/result", {
      bot_id: this.botId,
      request_id: requestId,
      result,
    }, 5_000);
  }

  async controlLoop(apiPath, concurrent = false) {
    while (this.running) {
      try {
        const command = await this.request(
          "GET",
          `${apiPath}?bot_id=${encodeURIComponent(this.botId)}`,
          null,
          30_000,
        );
        if (!command) continue;
        if (!concurrent) {
          await this.executeControlCommand(command);
          continue;
        }
        while (this.priorityCommands.size >= 8) {
          await Promise.race(this.priorityCommands);
        }
        const task = this.executeControlCommand(command)
          .catch((error) => this.logger("[连接] 红包请求失败:", error?.message || error));
        this.priorityCommands.add(task);
        task.finally(() => this.priorityCommands.delete(task));
      } catch {
        if (this.running) await new Promise((resolve) => setTimeout(resolve, 1_000));
      }
    }
  }
}
