(() => {
  const workspace = document.querySelector("[data-suite-workspace]");
  if (!workspace) return;

  const panels = Array.from(workspace.querySelectorAll("[data-skill-name]"));
  if (!panels.length) return;
  const directory = workspace.querySelector(".lab-suite-directory");
  const setCurrent = (links, href) => {
    for (const link of links) {
      if (link.getAttribute("href") === href) link.setAttribute("aria-current", "location");
      else link.removeAttribute("aria-current");
    }
  };

  function render() {
    const address = new URL(window.location.href);
    const target = address.hash.slice(1);
    const stage = document.getElementById(target);
    const linkedPanel = stage?.closest("[data-skill-name]");
    const requestedSkill = address.searchParams.get("skill");
    const panel = linkedPanel && panels.includes(linkedPanel)
      ? linkedPanel
      : panels.find(item => item.dataset.skillName === requestedSkill) || panels[0];
    const stages = Array.from(panel.querySelectorAll("[data-stage]"));
    const requestedStage = stage?.dataset.stage || (!target ? address.searchParams.get("stage") : null);
    const active = stages.find(item => item.dataset.stage === requestedStage) || stages[0];

    for (const item of panels) item.hidden = item !== panel;
    for (const item of stages) item.hidden = item !== active;
    setCurrent(directory.querySelectorAll("a"), "#" + panel.id);
    setCurrent(panel.querySelectorAll(".lab-suite-tabs a"), "#" + active.id);
  }

  workspace.addEventListener("click", event => {
    const link = event.target.closest('a[href^="#lab-suite-skill-"]');
    if (!link || event.defaultPrevented || event.button !== 0 ||
        event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const hash = link.getAttribute("href");
    const previousPanel = link.closest("[data-skill-name]");
    if (window.location.hash !== hash) history.pushState(null, "", hash);
    render();
    if (previousPanel && link.closest("[data-stage]")) {
      previousPanel.querySelector('.lab-suite-tabs a[aria-current="location"]')?.focus();
    }
  });
  window.addEventListener("hashchange", render);
  render();
  directory.hidden = false;
  for (const tabs of workspace.querySelectorAll(".lab-suite-tabs")) tabs.hidden = false;
  workspace.classList.add("lab-suite-workspace-ready");
})();
