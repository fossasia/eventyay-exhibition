document.addEventListener("DOMContentLoaded", () => {
    const purpose = document.querySelector("[data-exhibition-product-purpose]");
    const booth = document.querySelector("[data-exhibition-product-booth]");
    if (!purpose || !booth) return;

    // An exhibition product always includes a booth; a sponsorship keeps whatever the organizer chose.
    let sponsorshipBooth = booth.checked;

    const quotaOptions = document.querySelectorAll('[name="quota_option"]');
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
        if (existingQuota) {
            Array.from(existingQuota.options).forEach((option) => {
                if (!option.hasAttribute("data-booth-capacity")) return;
                option.hidden = !booth.checked;
                option.disabled = !booth.checked;
                if (!booth.checked && option.selected) existingQuota.value = "";
            });
        }
        if (newBooth) {
            if (!booth.checked) newBooth.checked = false;
            newBooth.disabled = selected !== "new" || !booth.checked;
        }
    };

    const sync = () => {
        if (purpose.value === "exhibition") {
            booth.checked = true;
            booth.disabled = true;
        } else {
            booth.checked = sponsorshipBooth;
            booth.disabled = false;
        }
        syncQuota();
    };

    booth.addEventListener("change", () => {
        sponsorshipBooth = booth.checked;
        syncQuota();
    });
    quotaOptions.forEach((option) => option.addEventListener("change", syncQuota));
    purpose.addEventListener("change", sync);
    sync();
});
