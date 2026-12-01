/* Page navigation is independent of the optional task interface. */
/* exported QuotaNavigation */
const QuotaNavigation = (() => {
  "use strict";
  const el = (id) => document.getElementById(id);
  const gap = () =>
    parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--card-gap")) || 20;
  function jumpTo(id) {
    const maximum = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
    const requested =
      id === "schedule-panel" ? 0 : el(id).getBoundingClientRect().top + window.scrollY - gap();
    window.scrollTo({
      top: Math.max(0, Math.min(requested, maximum)),
      behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
    });
  }
  const nodes = [...document.querySelectorAll(".page-nodes button")];
  const targets = nodes.map((button) => button.dataset.target);
  nodes.forEach((button) => button.addEventListener("click", () => jumpTo(button.dataset.target)));
  for (const [id, target] of [
    ["quota-chart-jump", "quota-chart-panel"],
    ["tasks-jump", "tasks-panel"],
    ["activity-jump", "activity-panel"],
    ["settings-jump", "settings-panel"],
  ])
    el(id)?.addEventListener("click", () => jumpTo(target));

  function trackScroll() {
    document.body.classList.toggle("page-scrolled", window.scrollY > 0);
    const tops = targets.map((id) => el(id).getBoundingClientRect().top + window.scrollY - gap());
    let index = 0;
    tops.forEach((top, i) => {
      if (window.scrollY >= top - 2) index = i;
    });
    if (
      window.scrollY > 0 &&
      window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 2
    )
      index = targets.length - 1;
    const fraction =
      index < tops.length - 1
        ? Math.max(0, Math.min(1, (window.scrollY - tops[index]) / (tops[index + 1] - tops[index])))
        : 0;
    nodes.forEach((node, i) => {
      if (i === index) node.setAttribute("aria-current", "location");
      else node.removeAttribute("aria-current");
      node.dataset.passed = String(i < index);
    });
    el("node-progress").style.height = ((index + fraction) / (tops.length - 1)) * 100 + "%";
  }
  window.addEventListener("scroll", trackScroll, { passive: true });
  window.addEventListener("resize", trackScroll);
  window.addEventListener("load", trackScroll);
  trackScroll();

  return Object.freeze({ refresh: trackScroll });
})();
