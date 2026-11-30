// Paging for the audit log and trace pages. The page number lives in the URL (?page=2), so Refresh, Back and a
// shared link all land on the same page. Rows are newest first, so page 1 is the latest.
const Pager = {
  page() {
    const n = parseInt(new URLSearchParams(location.search).get("page"), 10);
    return n > 0 ? n : 1;
  },

  href(n) {
    const url = new URL(location.href);
    if (n > 1) url.searchParams.set("page", n); else url.searchParams.delete("page");
    return url.pathname + url.search;
  },

  // Past the last page (rows were deleted, or a stale link): go to the last page instead. True when it is moving.
  clamp(page, size, total) {
    const last = Math.max(1, Math.ceil(total / size));
    if (page <= last) return false;
    location.replace(this.href(last));
    return true;
  },

  // Fills container with « First ‹ Newer · Page 2 of 7 · 51–100 of 342 · Older › Last », or empties it when one page holds everything.
  render(container, page, size, total) {
    container.replaceChildren();
    const last = Math.max(1, Math.ceil(total / size));
    if (last === 1) return;
    const link = (label, n, enabled) => {
      const a = document.createElement(enabled ? "a" : "span");
      a.textContent = label;
      if (enabled) a.href = this.href(n); else a.className = "off";
      return a;
    };
    const info = document.createElement("span");
    info.textContent = "Page " + page + " of " + last + " · " + ((page - 1) * size + 1) + "–" + Math.min(page * size, total) + " of " + total;
    container.append(link("« First", 1, page > 1), link("‹ Newer", page - 1, page > 1), info,
      link("Older ›", page + 1, page < last), link("Last »", last, page < last));
  },
};
