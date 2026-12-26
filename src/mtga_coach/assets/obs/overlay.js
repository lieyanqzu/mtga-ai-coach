"use strict";

// 直播参数只影响当前浏览器源，不向桌宠发送任何控制命令。
const params = new URLSearchParams(location.search);
const el = id => document.getElementById(id);
const stage = el("stage");
const pet = el("pet");
const viewport = el("viewport");
const solo = params.get("bubble") === "0";
const chat = !solo && params.get("chat") === "1";
const endpoint = "/obs/state" + (chat ? "?chat=1" : "");
const label = {
  SUGGEST: "行动建议", PRETHINK: "下回合预案", WARNING: "留意风险", MULLIGAN: "起手调度",
  THINKING: "思考中", DRAFT: "轮抓", WIN: "对局结束", CHAT: "旁聊", INFO: "提示"
};
function percent(name) {
  const value = Number(params.get(name));
  return value > 0 ? Math.min(100, value) / 100 : 1;
}
stage.classList.toggle("solo", solo);
stage.classList.toggle("left", params.get("side") === "left");
stage.style.opacity = percent("opacity");
function fit() {
  const ratio = Math.min(innerWidth / (solo ? 272 : 720), innerHeight / (solo ? 336 : 360));
  stage.style.transform = "scale(" + ratio * percent("scale") + ")";
}
fit();
window.addEventListener("resize", fit);

let face = "neutral";
let scrolling;
function render(frame) {
  stage.hidden = false;
  if (frame.face !== face) {
    pet.classList.remove("blink");
    face = frame.face;
    el("face").src = "/obs/" + face + ".png";
  }
  stage.style.setProperty("--accent", frame.accent);
  if (solo) return;
  const thinking = frame.thinking;
  el("bubble").hidden = !(thinking || frame.action || frame.warning || frame.reason || frame.question);
  el("kind").textContent = thinking ? label.THINKING : label[frame.badge] || label.INFO;
  el("time").textContent = thinking ? "" : frame.timestamp.slice(0, 5);
  el("question").textContent = chat ? frame.question : "";
  el("action").textContent = thinking ? "正在思考…" : frame.action;
  el("warning").textContent = !thinking && frame.warning ? "留意：" + frame.warning : "";
  el("reason").textContent = thinking ? "" : frame.reason;
  el("meta").textContent = thinking ? "" : frame.meta;

  // 长建议循环滚动，前后留出阅读时间；新消息从头开始。
  clearInterval(scrolling);
  viewport.scrollTop = 0;
  const distance = viewport.scrollHeight - viewport.clientHeight;
  if (distance > 1) {
    const started = performance.now();
    scrolling = setInterval(() => {
      const elapsed = (performance.now() - started) % (5000 + distance * 40);
      viewport.scrollTop = Math.min(distance, Math.max(0, (elapsed - 2500) / 40));
    }, 40);
  }
}
setInterval(() => {
  if (stage.hidden || face === "happy" || !el("blink").naturalWidth) return;
  pet.classList.add("blink");
  setTimeout(() => pet.classList.remove("blink"), 145);
}, 4800);

let previous = "";
let failures = 0;
async function refresh() {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 1600);
  try {
    const response = await fetch(endpoint, { cache: "no-store", signal: controller.signal });
    if (!response.ok) throw new Error("桌宠暂不可用");
    const raw = await response.text();
    if (previous !== raw) {
      render(JSON.parse(raw));
      previous = raw;
    }
    failures = 0;
  } catch {
    if (++failures >= 2) {
      stage.hidden = true;
      previous = "";
      clearInterval(scrolling);
    }
  } finally {
    clearTimeout(timer);
    setTimeout(refresh, failures ? Math.min(3000, failures * 750) : 400);
  }
}
refresh();
