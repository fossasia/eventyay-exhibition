(() => {
    const init = () => {
        const purpose = document.querySelector("[data-exhibition-product-purpose]");
        const booth = document.querySelector("[data-exhibition-product-booth]");
        if (!purpose || !booth) return;

        const quotaOptions = document.querySelectorAll('[name="quota_option"]');
        if (!quotaOptions.length) return;
        const existingGroup = document.querySelector("[data-exhibition-existing-quota]");
        const newGroup = document.querySelector("[data-exhibition-new-quota]");
        const existingQuota = document.getElementById("id_quota_add_existing");
        const newBooth = document.getElementById("id_quota_add_new_booth_capacity");

        const setGroup = (group, visible) => {
            if (!group) return;
            group.hidden = !visible;
            group.querySelectorAll("input, select").forEach((control) => {
                control.disabled = !visible;
            });
        };

        const syncQuota = () => {
            const selected = document.querySelector('[name="quota_option"]:checked')?.value;
            setGroup(existingGroup, selected === "existing");
            setGroup(newGroup, selected === "new");
            const includesBooth = purpose.value === "exhibition" || booth.checked;
            if (existingQuota) {
                Array.from(existingQuota.options).forEach((option) => {
                    if (!option.hasAttribute("data-booth-capacity")) return;
                    option.hidden = !includesBooth;
                    option.disabled = !includesBooth;
                    if (!includesBooth && option.selected) existingQuota.value = "";
                });
            }
            if (newBooth) {
                if (!includesBooth) newBooth.checked = false;
                newBooth.disabled = selected !== "new" || !includesBooth;
            }
        };

        quotaOptions.forEach((option) => option.addEventListener("change", syncQuota));
        purpose.addEventListener("change", syncQuota);
        booth.addEventListener("change", syncQuota);
        window.addEventListener("pageshow", syncQuota);
        syncQuota();
    };

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
