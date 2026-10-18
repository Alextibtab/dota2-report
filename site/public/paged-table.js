// Shared client-side paginator: renders only the visible page of rows from
// an embedded data array (tiny DOM regardless of dataset size).
// Usage: window.__pagedTables.init({ tbody|container, search, size, count,
//   prev, next, page, rows, rowHtml(row) -> html, searchOf(row) -> string,
//   emptyHtml? })
window.__pagedTables = (function () {
  const esc = (v) =>
    String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  function init(o) {
    let q = "", pageSize = Number(o.size.value) || 25, pageNo = 1;
    const filtered = () => {
      let f = q ? o.rows.filter((r) => o.searchOf(r).includes(q)) : o.rows;
      if (o.filterCheckbox && o.filterCheckbox.checked && o.filterOf) {
        f = f.filter(o.filterOf);
      }
      return f;
    };
    function render() {
      const f = filtered();
      const pages = Math.max(1, Math.ceil(f.length / pageSize));
      pageNo = Math.min(Math.max(1, pageNo), pages);
      const slice = f.slice((pageNo - 1) * pageSize, pageNo * pageSize);
      o.tbody.innerHTML = slice.length
        ? slice.map(o.rowHtml).join("")
        : o.emptyHtml || `<tr><td colspan="9" class="text-slate-500">no rows match</td></tr>`;
      o.count.textContent = `${f.length.toLocaleString("en-US")} rows`;
      o.page.textContent = `${pageNo} / ${pages}`;
      o.prev.disabled = pageNo <= 1;
      o.next.disabled = pageNo >= pages;
    }
    o.search.addEventListener("input", () => { q = o.search.value.trim().toLowerCase(); pageNo = 1; render(); });
    o.size.addEventListener("change", () => { pageSize = Number(o.size.value); pageNo = 1; render(); });
    if (o.filterCheckbox) {
      o.filterCheckbox.addEventListener("change", () => { pageNo = 1; render(); });
    }
    o.prev.addEventListener("click", () => { pageNo--; render(); scrollToTop(); });
    o.next.addEventListener("click", () => { pageNo++; render(); scrollToTop(); });
    // when the table sits in a scroll container (e.g. the campaign
    // matches/accounts tables), page changes should land at its top
    function scrollToTop() {
      const scroller = o.tbody.closest(".overflow-auto, .overflow-y-auto");
      if (scroller) scroller.scrollTop = 0;
    }
    render();
  }
  return { esc, init };
})();
