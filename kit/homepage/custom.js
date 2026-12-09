/* Kit tile: colour each place card by its text, and a click opens Kit on that place */
(() => {
  const places = ["bag", "f4", "fm1"], kit = "https://kit.example.com/#";
  const good = "All good", empty = ["Nothing tracked", "-", ""];
  const boxes = () => [...document.querySelectorAll("li#kit .service-block")];
  const tag = () => boxes().forEach((b) => {
    const v = ((b.querySelector(".service-block-value") || {}).textContent || "").trim();
    const s = v === good ? "good" : empty.includes(v) ? "empty" : "low";
    if (b.dataset.kit !== s) b.dataset.kit = s;
  });
  let queued = false;
  new MutationObserver(() => {
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => { queued = false; tag(); });
  }).observe(document.documentElement, { subtree: true, childList: true, characterData: true });
  tag();
  document.addEventListener("click", (e) => {
    const box = e.target instanceof Element ? e.target.closest("li#kit .service-block") : null;
    const place = box && places[boxes().indexOf(box)];
    if (!place) return;
    e.preventDefault();
    window.open(kit + place, "_blank", "noopener");
  });
})();
