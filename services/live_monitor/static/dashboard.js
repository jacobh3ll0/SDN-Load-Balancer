const $ = id => document.getElementById(id);
const clock = t => new Date(t * 1000).toTimeString().slice(0, 8);

function render(s) {
  $("ping").textContent = "Last ping: " + clock(s.now);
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
