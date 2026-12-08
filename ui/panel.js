import { App } from "@modelcontextprotocol/ext-apps";

const app = new App({ name: "Telemetria", version: "0.1.0" });
const el = (id) => document.getElementById(id);
const integer = new Intl.NumberFormat("pt-BR");
const percent = new Intl.NumberFormat("pt-BR", { maximumFractionDigits: 1 });
const clock = new Intl.DateTimeFormat("pt-BR", { dateStyle: "short", timeStyle: "short" });
const shortClock = new Intl.DateTimeFormat("pt-BR", { hour: "2-digit", minute: "2-digit" });
const states = {
  missing_context: "O Codex não informou o ID desta conversa. Informe o UUID para carregar as métricas.",
  invalid_context: "O ID informado difere do contexto da conversa ou tem formato inválido.",
  not_found: "O registro JSONL desta conversa ainda não está disponível neste Mac.",
  too_large: "O registro excede o limite de leitura de 128 MiB desta versão.",
};
let selected;
let busy = false;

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

function renderTurns(turns) {
  const list = el("turns");
  list.replaceChildren();
  el("recent").hidden = !turns.length;
  const max = Math.max(1, ...turns.map(({ durationMs }) => durationMs ?? 0));
  for (const turn of [...turns].reverse()) {
    const item = document.createElement("li");
    const time = date(turn.endedAt, shortClock) || "—";
    const interruption = turn.status === "interrupted" ? " · interrompido" : "";
    const label = span("turn-time", time + interruption);
    label.title = date(turn.endedAt);
    item.append(label, track(100 * (turn.durationMs ?? 0) / max), span("turn-value", duration(turn.durationMs)));
    list.append(item);
  }
}

function render(result) {
  const data = result?._meta?.telemetry;
  if (!data) {
    el("status").textContent = "O Codex não retornou os dados do painel.";
    return;
  }
  if (data.threadId) selected = data.threadId;
  if (data.status !== "ok") {
    el("metrics").hidden = true;
    el("subtitle").textContent = "Conversa local";
    el("status").textContent = states[data.status] || "Métricas indisponíveis.";
    el("select").hidden = !["missing_context", "invalid_context"].includes(data.status);
    return;
  }
  el("select").hidden = true;
  el("metrics").hidden = false;
  el("subtitle").textContent = data.model || "Conversa local";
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
  renderTurns(data.turns);
  renderLimits(data.limits);
  const status = data.active ? "Turno sem encerramento registrado" : "Atualização automática";
  el("status").textContent = data.partial ? `${status} · leitura parcial` : status;
}

function theme(context) {
  if (context?.theme === "light" || context?.theme === "dark") {
    document.documentElement.dataset.theme = context.theme;
  }
}

async function refresh() {
  if (busy) return;
  busy = true;
  el("refresh").disabled = true;
  try {
    render(await app.callServerTool({
      name: "telemetria",
      arguments: selected ? { threadId: selected } : {},
    }, { timeout: 10000 }));
  } catch {
    el("status").textContent = "Falha ao consultar as métricas. Use Atualizar para tentar novamente.";
  } finally {
    busy = false;
    el("refresh").disabled = false;
  }
}

el("refresh").addEventListener("click", refresh);
el("select").addEventListener("submit", (event) => {
  event.preventDefault();
  if (busy) return;
  selected = el("thread-id").value.trim();
  void refresh();
});
app.ontoolresult = render;
app.onhostcontextchanged = theme;
app.connect().then(() => {
  theme(app.getHostContext());
  el("refresh").disabled = false;
  const timer = window.setInterval(() => {
    if (!document.hidden && (selected || el("metrics").hidden)) {
      if (el("select").hidden) void refresh();
    }
  }, 6000);
  app.onteardown = async () => {
    window.clearInterval(timer);
    return {};
  };
}).catch(() => {
  el("status").textContent = "Não foi possível conectar o painel ao Codex.";
});
