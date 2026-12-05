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
  // One badge per service (WEB, WS), red when that service is down. A controller with one service sends none, so show UP
  const services = Object.entries(b.services || {});
  const badge = services.length
    ? `<span>${services.map(([name, up]) => `<span class="badge ${up ? "up" : "down"}">${name.toUpperCase()}</span>`).join(" ")}</span>`
    : b.healthy ? `<span class="badge up">UP</span>` : "";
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

// ---------- Node view (JointJS): the graph holds the boxes and links, the paper draws them into #paper ----------
const graph = new joint.dia.Graph({}, { cellNamespace: joint.shapes });
const paper = new joint.dia.Paper({
  el: $("paper"),
  model: graph,
  width: "100%",                      // fill the panel, the CSS gives #paper its size
  height: "100%",
  interactive: false,                 // view only, boxes can't be dragged around
  cellViewNamespace: joint.shapes,
});

const { width: W, height: H } = paper.getComputedSize();
const BOX_W = W * 0.2, BOX_H = 44;

// Body colours for each box state, the same as the mockup
const PLAIN = { fill: "#1f2733", stroke: "#3a4658" };
const GREEN = { fill: "rgba(63, 185, 80, .14)", stroke: "var(--good)" };
const RED   = { fill: "rgba(248, 81, 73, .14)", stroke: "var(--bad)" };
const AMBER = { fill: "rgba(210, 153, 34, .14)", stroke: "var(--warn)" };

// One box: a body, a coloured bar along the top (servers only), two lines of text,
// and a red X with a DOWN label that stays hidden until a server goes down
const Box = joint.dia.Element.define("lb.Box", {
  size: { width: BOX_W, height: BOX_H },
  attrs: {
    body:     { width: "calc(w)", height: "calc(h)", rx: 6, ry: 6, ...PLAIN },
    accent:   { width: "calc(w)", height: 3, fill: "none" },
    label:    { x: "calc(w/2)", y: "calc(h/2)", textAnchor: "middle", textVerticalAnchor: "middle", lineHeight: "1.4em",
                fill: "var(--text)", fontSize: 12, fontWeight: 700, fontFamily: "system-ui, sans-serif" },
    down:     { display: "none" },
    cross:    { d: "M 6 6 L calc(w-6) calc(h-6) M calc(w-6) 6 L 6 calc(h-6)",
                stroke: "var(--bad)", strokeWidth: 3, strokeLinecap: "round" },
    downBox:  { x: "calc(w/2-26)", y: "calc(h/2-10)", width: 52, height: 20, rx: 4, fill: "#1f2733", stroke: "var(--bad)" },
    downText: { x: "calc(w/2)", y: "calc(h/2)", text: "DOWN", textAnchor: "middle", textVerticalAnchor: "middle",
                fill: "var(--bad)", fontSize: 11, fontWeight: 700, fontFamily: "system-ui, sans-serif" },
  },
}, {
  markup: [
    { tagName: "rect", selector: "body" },
    { tagName: "rect", selector: "accent" },
    { tagName: "text", selector: "label" },
    { tagName: "g", selector: "down", children: [        // grouped so one attr shows or hides all three
      { tagName: "path", selector: "cross" },
      { tagName: "rect", selector: "downBox" },
      { tagName: "text", selector: "downText" },
    ] },
  ],
});

// Policy and Rate limit are settings, not machines, so they get the dashed orange pill look
const PILL = { body: { rx: 18, ry: 18, fill: "rgba(240, 136, 62, .10)", stroke: "var(--config)", strokeDasharray: "4 3" } };

// Adds a box centred at x% across and y% down the paper, the same numbers as the mockup
function addBox(x, y, text, attrs = {}) {
  return new Box()
    .position(x * W / 100 - BOX_W / 2, y * H / 100 - BOX_H / 2)
    .attr("label/text", text)
    .attr(attrs)
    .addTo(graph);
}

// Links from the settings pills are dotted orange, round caps turn each short dash into a dot
const CONFIG_LINE = { stroke: "var(--config)", strokeDasharray: "1 5", strokeLinecap: "round" };

// A line between two boxes, grey unless lineAttrs says otherwise
function addLink(a, b, lineAttrs = {}) {
  return new joint.shapes.standard.Link()
    .source(a)
    .target(b)
    .attr("line", { stroke: "#3a4658", strokeWidth: 2, targetMarker: null, ...lineAttrs })   // null removes the arrowhead
    .addTo(graph);
}

const nodes = {
  policy: addBox(38, 7, "Policy", PILL),
  rate:   addBox(62, 7, "Rate limit", PILL),
  lb:     addBox(50, 34, "Load balancer"),
  s1:     addBox(50, 60, "OpenFlow Switch\n(s1)"),
  h5:     addBox(12, 38, "Client h5"),
  h6:     addBox(12, 66, "Client h6"),
};
["h1", "h2", "h3", "h4"].forEach((name, i) => {
  nodes[name] = addBox(88, 16 + i * 24, `Web server ${name}`, { accent: { fill: `var(--${name})` } });
});

addLink(nodes.policy, nodes.lb, CONFIG_LINE);
addLink(nodes.rate, nodes.lb, CONFIG_LINE);

// Each link points the way the dots travel: clients -> s1 -> load balancer -> s1 -> servers.
// s1 <-> load balancer is two links drawn on top of each other, one per direction,
// because sendToken's "reverse" option is broken in JointJS 4.3.5 (it renames calcMode to calc-mode)
const links = {
  h5: addLink(nodes.h5, nodes.s1),
  h6: addLink(nodes.h6, nodes.s1),
  toLb: addLink(nodes.s1, nodes.lb),
  fromLb: addLink(nodes.lb, nodes.s1),
};
["h1", "h2", "h3", "h4"].forEach(name => links[name] = addLink(nodes.s1, nodes[name]));

// Updates the boxes from the controller's state: text, Load balancer status, down servers and limited clients
function updateNodes(s) {
  nodes.lb.attr("body", s.controller_online ? GREEN : RED);
  if (s.backends.length === 0) return;                                  // controller hasn't published anything yet

  const subnet = s.backends[0].ip.split(".").slice(0, 3).join(".");     // "10.77.0.1" -> "10.77.0", same rule as lb_net.py
  nodes.policy.attr("label/text", `Policy\n(${s.policy})`);
  nodes.rate.attr("label/text", `Rate limit\n(${s.rate_kbps ? s.rate_kbps + " kbit/s" : "off"})`);
  nodes.lb.attr("label/text", `Load balancer\n(${subnet}.100)`);

  ["h5", "h6"].forEach(name => {
    const ip = `${subnet}.${name.slice(1)}`;                            // "h5" -> "10.77.0.5"
    nodes[name].attr({
      label: { text: `Client ${name}\n(${ip})` },
      body: s.limited.includes(ip) ? AMBER : PLAIN,
    });
  });

  s.backends.forEach(b => {
    nodes[b.name].attr({
      label: { text: `Web server ${b.name}\n(${b.ip})` },
      accent: { fill: b.healthy ? `var(--${b.name})` : "var(--bad)" },
      down: { display: b.healthy ? "none" : "inline" },
    });
  });
}

// ---------- Moving dots: one per new connection, client -> s1 -> load balancer -> s1 -> server ----------
const DOT_SPEED = 300;          // pixels per second, so long and short links take the right amount of time
const MAX_DOTS = 10;            // most dots launched per poll, so a flood doesn't turn the diagram into a smear
let lastAssigned = null;        // time of the newest assignment already drawn, null until the first poll

// Moves one dot along a list of legs, each leg is [link, backwards], one after another, then calls done().
// Moved by hand every frame: JointJS's sendToken uses SVG animation, which left dots parked at the
// paper's top-left corner (the flashing triangle under the heading) instead of on the client links
function moveDot(colour, legs, done) {
  if (legs.length === 0) return done && done();
  const [link, backwards] = legs[0];
  const view = link.findView(paper);
  const duration = view.getConnectionLength() / DOT_SPEED * 1000;
  const dot = joint.V("circle", { r: 5, fill: colour }).appendTo(paper.getLayerNode("cells"));
  const began = performance.now();

  function frame(now) {
    const progress = Math.min((now - began) / duration, 1);     // 0 at the start of the leg, 1 at the end
    const point = view.getPointAtRatio(backwards ? 1 - progress : progress);
    dot.attr({ cx: point.x, cy: point.y });
    if (progress < 1) return requestAnimationFrame(frame);
    dot.remove();
    moveDot(colour, legs.slice(1), done);
  }
  frame(began);       // place it on the link straight away, so it is never drawn at (0, 0)
}

// One connection: grey up to the load balancer, then the server's colour down to the server and back to the client
function sendDot(client, backend) {
  if (!links[client] || !links[backend]) return;
  moveDot("var(--muted)", [[links[client], false], [links.toLb, false]], () =>
    moveDot(`var(--${backend})`, [
      [links.fromLb, false], [links[backend], false],      // load balancer -> s1 -> server
      [links[backend], true], [links[client], true],       // reply: server -> s1 -> client
    ]));
}

// Launches a dot for each connection assigned since the last poll, spaced out like the real ones were
function launchDots(assignments) {
  if (lastAssigned === null) {                                   // first poll after page load: don't replay history
    lastAssigned = assignments.length ? assignments.at(-1).time : 0;
    return;
  }
  const fresh = assignments.filter(a => a.time > lastAssigned);
  if (fresh.length === 0) return;
  lastAssigned = fresh.at(-1).time;

  const step = Math.ceil(fresh.length / MAX_DOTS);               // in a flood, only every step-th connection gets a dot
  fresh.filter((a, i) => i % step === 0).forEach(a => {
    const delay = (a.time - fresh[0].time) * 1000;               // keep the real gaps between connections
    setTimeout(() => sendDot("h" + a.client.split(".")[3], a.backend), delay);   // "10.77.0.5" -> "h5"
  });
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

  updateNodes(s);
  launchDots(s.assignments);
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
