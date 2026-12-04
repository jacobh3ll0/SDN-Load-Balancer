const $ = id => document.getElementById(id);
const clock = t => new Date(t * 1000).toTimeString().slice(0, 8);

// The red X and DOWN label displayed when a backend is down
const DOWN_X = `
  <svg class="x" viewBox="0 0 100 100" preserveAspectRatio="none">
    <line x1="6" y1="6" x2="94" y2="94"/>
    <line x1="94" y1="6" x2="6" y2="94"/>
  </svg>
  <div class="down-label">DOWN</div>`;

// Small line chart of requests per second, drawn in a 120 x 40 box and stretched to fit the card
function spark(series, colour, max) {
  const points = series.map((value, i) => {
    const x = i * 120 / (series.length - 1);
    const y = 38 - (value / max) * 34;
    return `${x},${y}`;
  }).join(" ");

  // Return the svg for use a card
  return `
    <svg class="spark" viewBox="0 0 120 40" preserveAspectRatio="none">
      <polygon points="0,40 ${points} 120,40" fill="${colour}" opacity="0.18"/>
      <polyline points="${points}" fill="none" stroke="${colour}" stroke-width="1.6" vector-effect="non-scaling-stroke"/>
    </svg>`;
}

// A single backend card
function card(b, max) {
  const colour = `var(--${b.name})`;
  const downClass = b.healthy ? "" : "down";
  const badge = b.healthy ? `<span class="badge up">UP</span>` : "";
  const cross = b.healthy ? "" : DOWN_X;

  return `
    <div class="card ${downClass}" style="--accent: ${colour}">
      <div class="top">
        <span class="name">${b.name}: ${b.ip}</span>
        ${badge}
      </div>
      <div class="rps">${b.rps.toFixed(1)} <small>requests / s</small></div>
      ${spark(b.series.slice(0, -1), colour, max)}
      <div class="stats">
        <div>Active<b>${b.active}</b></div>
        <div>Assigned<b>${b.total.toLocaleString()}</b></div>
        <div>Weight<b>${b.weight}</b></div>
      </div>
      ${cross}
    </div>`;
}

// One row of the events table, e is {time, kind, text} from the monitor's feed
function eventRow(e) {
  return `
    <tr>
      <td class="time">${clock(e.time)}</td>
      <td class="k-${e.kind}">${e.kind.toUpperCase()}</td>
      <td>${e.text}</td>
    </tr>`;
}

// Share of requests: one bar split by how many requests each backend served, with a label under each part
function shareBar(backends) {
  const total = backends.reduce((sum, b) => sum + b.served, 0);
  if (total === 0) return `<div class="bar"></div><div class="empty">No requests yet</div>`;

  let start = 0;                 // where the current segment starts, in % of the bar's width
  let segments = "";
  let labels = "";

  backends.forEach((b, i) => {
    const pct = 100 * b.served / total;
    const colour = `var(--${b.name})`;
    const lineHeight = i % 2 === 0 ? 8 : 26;    // every other label sits lower so neighbours don't overlap

    segments += `<span style="width: ${pct}%; background: ${colour}"></span>`;
    labels += `
      <div class="callout" style="left: ${start + pct / 2}%">
        <span class="line" style="height: ${lineHeight}px; background: ${colour}"></span>
        ${b.name}: ${pct.toFixed(1)}%
      </div>`;
    start += pct;
  });

  return `<div class="bar">${segments}</div><div class="callouts">${labels}</div>`;
}

// One row of the clients table
function clientRow(c) {
  const status = c.limited
    ? `<td class="k-limited">LIMITED (${c.dropped} dropped)</td>`
    : `<td class="k-ok">normal</td>`;
  return `
    <tr>
      <td>${c.ip}</td>
      <td>${c.requests.toLocaleString()}</td>
      <td>${c.rps.toFixed(1)}</td>
      <td>${c.rejected}</td>
      ${status}
    </tr>`;
}

// Total row under the clients, each cell is the sum of its column
function clientsTotal(clients) {
  const sum = key => clients.reduce((total, c) => total + c[key], 0);
  return `
    <tr>
      <td>Total</td>
      <td>${sum("requests").toLocaleString()}</td>
      <td>${sum("rps").toFixed(1)}</td>
      <td>${sum("rejected")}</td>
      <td></td>
    </tr>`;
}

function render(s) {
  $("ping").textContent = "Last ping: " + clock(s.now);

  const max = Math.max(1, ...s.backends.flatMap(b => b.series));   // same scale for all four sparklines
  $("cards").innerHTML = s.backends.map(b => card(b, max)).join("");

  // ASSIGNED happens on every connection, the node view shows those, so the table keeps only the rarer events
  const events = s.feed.filter(e => e.kind !== "assigned");
  $("events").innerHTML = events.map(eventRow).join("");

  $("share").innerHTML = shareBar(s.backends);

  $("clients").innerHTML = s.clients.map(clientRow).join("");
  $("clients-total").innerHTML = clientsTotal(s.clients);
}

async function tick() {
  try {
    const res = await fetch("/api/state", { cache: "no-store" });
    render(await res.json());
  } catch (err) {
    $("ping").textContent = "Last ping: monitor unreachable";
  }
}
tick();
setInterval(tick, 1000);
