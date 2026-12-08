import { App } from "@modelcontextprotocol/ext-apps";

const app = new App({ name: "Telemetria", version: "0.2.0" });
const el = (id) => document.getElementById(id);
const integer = new Intl.NumberFormat("pt-BR");
const percent = new Intl.NumberFormat("pt-BR", { maximumFractionDigits: 1 });
const clock = new Intl.DateTimeFormat("pt-BR", { dateStyle: "short", timeStyle: "short" });
const turnClock = new Intl.DateTimeFormat("pt-BR", {
  day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit",
});
const refreshClock = new Intl.DateTimeFormat("pt-BR", { timeStyle: "medium" });
const REFRESH_INTERVAL_MS = 6000;
const TURN_PAGE_SIZE = 8;
const EFFORT_LABELS = {
  none: "desativado", minimal: "mínimo", low: "baixo", medium: "médio", high: "alto",
  xhigh: "extra alto", max: "máximo", ultra: "ultra",
};
const states = {
  missing_context: "O Codex não informou o ID desta conversa. Informe o UUID para carregar as métricas.",
  invalid_context: "O ID informado difere do contexto da conversa ou tem formato inválido.",
  not_found: "O registro JSONL desta conversa ainda não está disponível neste Mac.",
  too_large: "O registro excede o limite de leitura de 128 MiB desta versão.",
};
let selected;
let ready = false;
let busy = false;
let timer;
let needsSelection = false;
let hasPolledMetrics = false;
let lastReadAt;
let turnOffset = 0;

function duration(ms) {
  if (!Number.isFinite(ms)) return "—";
  if (ms < 1000) return `${integer.format(ms)} ms`;
  if (ms < 10000) return `${percent.format(ms / 1000)} s`;
  const seconds = Math.round(ms / 1000);
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min ${seconds % 60} s`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return minutes % 60 ? `${hours} h ${minutes % 60} min` : `${hours} h`;
  const days = Math.floor(hours / 24);
  const dayText = days === 1 ? "1 dia" : `${days} dias`;
  return hours % 24 ? `${dayText} ${hours % 24} h` : dayText;
}

function date(value, format = clock) {
  if (value == null) return "";
  const resolved = new Date(value);
  return Number.isFinite(resolved.getTime()) ? format.format(resolved) : "";
}

function span(className, text) {
  const result = document.createElement("span");
  result.className = className;
  if (text) result.textContent = text;
  return result;
}

function track(value) {
  const root = span("track");
  const fill = span("bar");
  fill.style.width = `${Math.min(100, Math.max(0, value))}%`;
  root.setAttribute("aria-hidden", "true");
  root.append(fill);
  return root;
}

function renderLimits(limits) {
  const container = el("limits");
  container.replaceChildren();
  if (!limits.length) {
    const empty = document.createElement("p");
    empty.className = "caption";
    empty.textContent = "Sem amostra registrada.";
    container.append(empty);
  }
  for (const sample of limits) {
    const row = document.createElement("div");
    row.className = "limit";
    const head = document.createElement("div");
    head.className = "limit-head";
    const window = sample.minutes == null ? "Janela de uso" : duration(sample.minutes * 60000);
    head.append(span("", window), span("", `${percent.format(sample.usedPercent)}% usado`));
    const observed = date(sample.observedAt);
    const resets = sample.resetsAt == null ? "" : date(sample.resetsAt * 1000);
    const caption = document.createElement("p");
    caption.className = "caption";
    caption.textContent = [
      observed && `Amostra ${observed}`,
      resets && `Renovação ${resets}`,
    ].filter(Boolean).join(" · ");
    row.append(head, track(sample.usedPercent), caption);
    container.append(row);
  }
}

function renderTurns(data) {
  const turns = data.history ?? [...(data.turns ?? [])].reverse();
  const total = data.turnCount ?? turns.length;
  turnOffset = data.turnOffset ?? 0;
  const list = el("turns");
  list.replaceChildren();
  el("recent").hidden = !turns.length;
  el("turn-pages").hidden = total <= TURN_PAGE_SIZE;
  el("newer-turns").disabled = turnOffset === 0;
  el("older-turns").disabled = turnOffset + turns.length >= total;
  setText("turn-page", `${turnOffset + 1}–${turnOffset + turns.length} de ${total}`);
  const max = Math.max(1, ...turns.map(({ durationMs }) => durationMs ?? 0));
  for (const turn of turns) {
    const item = document.createElement("li");
    const main = document.createElement("div");
    main.className = "turn-main";
    main.append(
      span("turn-origin", turn.agent ? `Subagente · ${turn.agent}` : "Conversa principal"),
      span("turn-value", turn.status === "running" ? "Em andamento" : duration(turn.durationMs)),
    );
    const stamp = turn.startedAt || turn.endedAt;
    const status = { interrupted: "Interrompido", failed: "Falhou" }[turn.status];
    const detail = span("turn-meta", [date(stamp, turnClock), status].filter(Boolean).join(" · "));
    detail.title = date(stamp);
    const effort = EFFORT_LABELS[turn.reasoningEffort];
    const config = span("turn-model",
      `${turn.model || "Modelo indisponível"} · ${effort ? `Raciocínio ${effort}` : "Raciocínio indisponível"}`);
    item.append(main, detail, config);
    if (turn.durationMs != null) item.append(track(100 * turn.durationMs / max));
    list.append(item);
  }
}

function setText(id, text) {
  const node = el(id);
  if (node.textContent !== text) node.textContent = text;
}

function indicator(state, label) {
  const node = el("live");
  node.dataset.state = state;
  node.title = lastReadAt ? `Última leitura às ${refreshClock.format(lastReadAt)}` : label;
  setText("live-label", label);
}

function retry() {
  indicator("retry", "Reconectando");
  setText("status", "Falha na atualização. O painel tentará de novo automaticamente.");
}

function render(result) {
  const data = result?._meta?.telemetry;
  if (!data) {
    retry();
    return false;
  }
  if (data.threadId) selected = data.threadId;
  needsSelection = data.status === "missing_context" || data.status === "invalid_context";
  el("select").hidden = !needsSelection;
  if (data.status !== "ok") {
    el("metrics").hidden = true;
    setText("subtitle", "Conversa local");
    setText("status", states[data.status] || "Métricas indisponíveis.");
    indicator("waiting", data.status === "not_found" ? "Aguardando sessão" : "Indisponível");
    return false;
  }
  el("metrics").hidden = false;
  lastReadAt = new Date();
  indicator("live", "Ao vivo");
  setText("subtitle", data.model || "Conversa local");
  const input = data.tokens?.input_tokens;
  const cached = data.tokens?.cached_input_tokens;
  for (const [id, value] of Object.entries({
    input, cached, output: data.tokens?.output_tokens, reasoning: data.tokens?.reasoning_output_tokens,
  })) {
    el(id).textContent = Number.isFinite(value) ? integer.format(value) : "—";
  }
  el("cache-rate").textContent = input > 0 && cached != null
    ? `${percent.format(cached / input * 100)}% da entrada veio do cache.` : "";
  el("duration").textContent = duration(data.durationMs);
  el("commands").textContent = duration(data.commandsMs);
  el("first-token").textContent = duration(data.firstTokenMs);
  el("coverage").textContent = data.finishedTurns
    ? `${data.timedTurns} de ${data.finishedTurns} turnos com duração registrada.` : "Sem turnos encerrados no registro.";
  renderTurns(data);
  renderLimits(data.limits);
  const notices = [];
  if (data.active) notices.push("Turno sem encerramento registrado");
  if (data.partial) notices.push("Leitura parcial do registro");
  setText("status", notices.join(" · "));
  return true;
}

function theme(context) {
  if (context?.theme === "light" || context?.theme === "dark") {
    document.documentElement.dataset.theme = context.theme;
  }
}

function scheduleRefresh() {
  window.clearTimeout(timer);
  if (ready && !document.hidden && !needsSelection) {
    timer = window.setTimeout(refresh, REFRESH_INTERVAL_MS);
  }
}

async function refresh() {
  if (!ready || busy || document.hidden || needsSelection) return;
  const requestedThread = selected;
  busy = true;
  try {
    const args = requestedThread ? { threadId: requestedThread } : {};
    if (turnOffset) args.turnOffset = turnOffset;
    const result = await app.callServerTool({
      name: "telemetria",
      arguments: args,
    }, { timeout: 10000 });
    const resultThread = result?._meta?.telemetry?.threadId;
    if (ready && (selected === requestedThread || selected === resultThread)) {
      hasPolledMetrics = render(result) || hasPolledMetrics;
    }
  } catch {
    if (ready && selected === requestedThread) retry();
  } finally {
    busy = false;
    scheduleRefresh();
  }
}

function visibilityChanged() {
  window.clearTimeout(timer);
  if (!document.hidden) void refresh();
}

function changeTurnPage(delta) {
  if (!ready || busy) return;
  turnOffset += delta;
  window.clearTimeout(timer);
  void refresh();
}

el("newer-turns").addEventListener("click", () => changeTurnPage(-TURN_PAGE_SIZE));
el("older-turns").addEventListener("click", () => changeTurnPage(TURN_PAGE_SIZE));
el("select").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!ready || busy) return;
  selected = el("thread-id").value.trim();
  turnOffset = 0;
  needsSelection = false;
  el("select").hidden = true;
  indicator("waiting", "Consultando");
  void refresh();
});
app.ontoolresult = (result) => {
  if (!hasPolledMetrics) {
    render(result);
    if (!busy) scheduleRefresh();
  }
};
app.onhostcontextchanged = theme;
app.onteardown = async () => {
  ready = false;
  window.clearTimeout(timer);
  document.removeEventListener("visibilitychange", visibilityChanged);
  return {};
};
app.connect().then(() => {
  ready = true;
  theme(app.getHostContext());
  document.addEventListener("visibilitychange", visibilityChanged);
  void refresh();
}).catch(() => {
  indicator("waiting", "Desconectado");
  setText("status", "Não foi possível conectar o painel ao Codex. Reabra a aba para tentar novamente.");
});
