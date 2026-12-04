const workflowSearch = document.getElementById("workflow-search");
const workflowRows = Array.from(document.querySelectorAll("[data-workflow-row]"), row => ({
  row,
  name: row.querySelector("[data-workflow-name]").textContent.toLocaleLowerCase(),
}));
const workflowNoResults = document.getElementById("workflow-no-results");
const workflowSearchStatus = document.getElementById("workflow-search-status");

document.getElementById("workflow-search-label").hidden = false;
workflowSearch.addEventListener("input", () => {
  const query = workflowSearch.value.trim().toLocaleLowerCase();
  let count = 0;
  for (const {row, name} of workflowRows) {
    row.hidden = !name.includes(query);
    if (!row.hidden) count++;
  }
  workflowNoResults.hidden = count !== 0;
  workflowSearchStatus.textContent = `找到 ${count} 个工作流`;
});
