"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const builtin = process.platform === "linux" && process.env.ELAINAQQ_HEADLESS_RUNTIME === "builtin";

function configurePreload(grabPreloadPath) {
  const { app, session, ipcMain, webContents } = require("electron");
  const grabNickName = process.env.ELAINAQQ_GRAB_NICKNAME || "";
  const applyPreload = (target) => {
    try {
      const list = target.getPreloads?.() || [];
      if (!list.includes(grabPreloadPath)) target.setPreloads([...list, grabPreloadPath]);
    } catch (error) {
      console.error("[ElainaQQ] 设置会话预加载失败:", error);
    }
  };
  const configureGrab = () => {
    if (session.defaultSession) applyPreload(session.defaultSession);
    app.on("session-created", applyPreload);
    app.on("web-contents-created", (_event, contents) => {
      if (!contents.isDestroyed() && contents.session) applyPreload(contents.session);
    });
  };
  if (app.isReady()) configureGrab();
  else app.whenReady().then(configureGrab).catch(reportPreloadError);

  ipcMain.handle("elainaqq:whoami", (event) => ({ wcId: event.sender.id, nickName: grabNickName }));
  ipcMain.on("elainaqq:grab-log", (_event, text) => console.log("[ElainaQQ][grab]", text));
  const grabLogPath = process.env.ELAINAQQ_GRAB_LOG || "";
  if (!grabLogPath) return;
  ipcMain.on("elainaqq:grab-file", (_event, text) => {
    try {
      fs.appendFileSync(grabLogPath, String(text) + "\n");
    } catch (error) {
      console.error("[ElainaQQ] 写入预加载日志失败:", error);
    }
  });

  const watchPath = grabLogPath.replace(/grab_result\.jsonl$/, "grab_task.json");
  let lastTaskMtime = 0;
  fs.watchFile(watchPath, { interval: 400 }, (current) => {
    if (!current.mtimeMs || current.mtimeMs === lastTaskMtime) return;
    lastTaskMtime = current.mtimeMs;
    try {
      const task = JSON.parse(fs.readFileSync(watchPath, "utf8"));
      for (const contents of webContents.getAllWebContents()) {
        try {
          if (!contents.isDestroyed()) contents.send("elainaqq:grab-go", task);
        } catch (error) {
          console.error("[ElainaQQ] 预加载任务通知失败:", error);
        }
      }
    } catch (error) {
      console.error("[ElainaQQ] 读取预加载任务失败:", error);
    }
  });
}

function reportPreloadError(error) {
  console.error("[ElainaQQ] 可选预加载初始化失败:", error);
}

async function launch() {
  const child = process.argv.some((arg) =>
    arg.startsWith("--type=") || arg.startsWith("--pcqq-platform-channel-handle") || arg.startsWith("--loadapp")
  );
  const entry = process.env.ELAINAQQ_BRIDGE_ENTRY;
  if (builtin) {
    // 仅使用 QQ 主进程的 Node.js 环境，不运行 QQ 窗口入口或预加载脚本。
    if (child) return;
    if (!entry) throw new Error("缺少 ELAINAQQ_BRIDGE_ENTRY");
    await require("electron").app.whenReady();
    await import(pathToFileURL(entry).href);
    return;
  }
  if (!child && entry && process.env.ELAINAQQ_GRAB_PRELOAD) {
    try {
      configurePreload(process.env.ELAINAQQ_GRAB_PRELOAD);
    } catch (error) {
      reportPreloadError(error);
    }
  }
  if (process.env.ELAINAQQ_SKIP_QQ_UI !== "1") {
    const backup = path.join(__dirname, "package.json.elainaqq-original");
    const { main } = JSON.parse(fs.readFileSync(backup, "utf8"));
    if (main) require(path.resolve(__dirname, main));
  }
  if (!child && entry) {
    const wrapper = path.join(__dirname, "wrapper.node");
    if (fs.existsSync(wrapper)) process.env.ELAINAQQ_WRAPPER_PATH = wrapper;
    import(pathToFileURL(entry).href).catch((error) => {
      console.error("[ElainaQQ] 运行时加载失败:", error);
    });
  }
}

launch().catch((error) => {
  console.error("[ElainaQQ] QQ 主入口加载失败:", error);
  if (builtin) process.exit(1);
});
