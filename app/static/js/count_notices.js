/** Закриття системних повідомлень на сторінці підрахунку. Текст зникає і з сесії. */
(function () {
    const box = document.getElementById("ccNotices");
    if (!box) return;
    const cfgEl = document.getElementById("ccConfig");
    let cfg = {};
    try {
        cfg = cfgEl ? JSON.parse(cfgEl.textContent) : {};
    } catch (e) {
        cfg = {};
    }
    box.addEventListener("click", (e) => {
        const btn = e.target.closest(".cc-notice-close");
        if (!btn) return;
        const item = btn.closest(".cc-notice-item");
        const text = (item && item.dataset.warning) || "";
        if (item) item.remove();
        if (!box.querySelector(".cc-notice-item")) box.remove();
        if (cfg.readOnly || !cfg.carId || !text) return;
        fetch("/panel/count/" + cfg.carId + "/dismiss-warning", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                day: cfg.dayIso,
                counter_id: cfg.counterId,
                panelType: cfg.panelType,
                text: text,
            }),
        }).catch(() => {});
    });
})();
