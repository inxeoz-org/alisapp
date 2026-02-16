(function () {
  function escapeHtml(s) {
    return String(s || "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  function getCSRF() {
    return (window.frappe && frappe.csrf_token) ? frappe.csrf_token : null;
  }

  async function postJson(url, data) {
    const csrf = getCSRF();
    const r = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        ...(csrf ? { "X-Frappe-CSRF-Token": csrf } : {})
      },
      body: JSON.stringify(data || {})
    });
    const j = await r.json();
    if (j.exc || j.exception) {
      if (j._server_messages) {
        try {
          const msgs = JSON.parse(j._server_messages);
          const pretty = msgs.map(m => {
            try { return (JSON.parse(m).message || m); } catch(e) { return m; }
          }).join(" | ");
          throw new Error(pretty);
        } catch (e) {
          throw new Error(j._server_messages);
        }
      }
      throw new Error(j.exception || "Server error");
    }
    return j.message;
  }

  async function ensureCitizenLogin() {
    const me = await postJson("/api/method/alisapp.citizen_api.me", {});
    if (!me || me.is_guest) {
      const next = encodeURIComponent(window.location.pathname);
      window.location.href = `/citizen/login?next=${next}`;
      return null;
    }
    return me; // {ok,is_guest,citizen}
  }

  // ---- IMPORTANT: Replace these HTML blocks by copying exact markup from your wireframe ----
  function renderStatus() {
    return `<div class="bg-white rounded-xl shadow p-6">
      <h3 class="text-xl font-semibold mb-2">Application Status</h3>
      <p class="text-gray-600">Wireframe UI will be pasted here next.</p>
    </div>`;
  }

  function renderNotifications() {
    return `<div class="bg-white rounded-xl shadow p-6">
      <h3 class="text-xl font-semibold mb-2">Notifications</h3>
      <p class="text-gray-600">Wireframe UI will be pasted here next.</p>
    </div>`;
  }

  function renderProfile(me) {
    const c = me && me.citizen ? me.citizen : {};
    return `<div class="bg-white rounded-xl shadow p-6">
      <h3 class="text-xl font-semibold mb-4">Profile Settings</h3>
      <div class="grid gap-3">
        <div><b>Name:</b> ${escapeHtml(c.citizen_name)}</div>
        <div><b>Mobile:</b> ${escapeHtml(c.mobile_no)}</div>
        <div><b>Email:</b> ${escapeHtml(c.email_id)}</div>
      </div>
    </div>`;
  }

  function renderApproved() {
    return `<div class="bg-white rounded-xl shadow p-6">
      <h3 class="text-xl font-semibold mb-2">Approved Licence</h3>
      <p class="text-gray-600">Wireframe UI will be pasted here next.</p>
    </div>`;
  }

  // ---- Shell Layout ----
  // Copy your exact sidebar/topbar layout from wireframe here.
  // For now, minimal wrapper:
  function renderShell(title, innerHtml) {
    return `<div class="min-h-screen bg-gray-50">
      <div class="max-w-6xl mx-auto p-4 lg:p-8">
        <div class="mb-4 text-2xl font-bold">${escapeHtml(title || "")}</div>
        ${innerHtml}
      </div>
    </div>`;
  }

  // ---- Boot ----
  ensureCitizenLogin().then(me => {
    if (!me) return;

    const page = (window.CITIZEN_PAGE || "").toLowerCase();
    const title = window.CITIZEN_PAGE_TITLE || "Citizen Portal";

    let content = "";
    if (page === "status") content = renderStatus();
    else if (page === "notifications") content = renderNotifications();
    else if (page === "profile") content = renderProfile(me);
    else if (page === "approved") content = renderApproved();
    else content = `<div class="bg-white rounded-xl shadow p-6">Page not found.</div>`;

    document.getElementById("citizen-root").innerHTML = renderShell(title, content);
  }).catch(err => {
    document.getElementById("citizen-root").innerHTML =
      `<div class="max-w-3xl mx-auto p-6">
        <div class="bg-red-50 border border-red-200 text-red-800 rounded-lg p-4">
          ${escapeHtml(err.message || String(err))}
        </div>
      </div>`;
  });
})();
