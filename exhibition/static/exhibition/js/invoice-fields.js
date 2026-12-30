(function () {
    'use strict';
    function initialize(picker) {
        const tools = picker.querySelector('[data-invoice-field-tools]');
        const search = picker.querySelector('[data-invoice-field-search]');
        const groups = Array.from(picker.querySelectorAll('[data-invoice-field-group]'));
        const rows = Array.from(picker.querySelectorAll('[data-invoice-field-option]'));
        const count = picker.querySelector('[data-invoice-field-count]');
        const empty = picker.querySelector('[data-invoice-field-empty]');
        const hiddenSummary = picker.querySelector('[data-invoice-field-hidden-summary]');
        const hiddenCount = picker.querySelector('[data-invoice-field-hidden-count]');
        const buttons = Array.from(picker.querySelectorAll('[data-invoice-field-select]'));
        if (!tools || !search || !count || !empty) return;
        tools.hidden = false;
        function updateCount() {
            const selected = rows.filter(row => row.querySelector('input[type=checkbox]').checked);
            count.textContent = String(selected.length);
            const hidden = selected.filter(row => row.hidden).length;
            if (hiddenSummary && hiddenCount) {
                hiddenCount.textContent = String(hidden);
                hiddenSummary.hidden = !hidden;
            }
        }
        function filter() {
            const term = search.value.trim().toLocaleLowerCase();
            let any = false;
            groups.forEach(group => {
                let visible = false;
                group.querySelectorAll('[data-invoice-field-option]').forEach(row => {
                    row.hidden = Boolean(term) && !row.textContent.toLocaleLowerCase().includes(term);
                    visible = visible || !row.hidden;
                });
                group.hidden = !visible;
                any = any || visible;
            });
            empty.hidden = any;
            buttons.forEach(button => {
                button.textContent = term ? button.dataset.matchingLabel : button.dataset.globalLabel;
                button.disabled = !any;
            });
            updateCount();
        }
        buttons.forEach(button => {
            button.addEventListener('click', () => {
                const selection = button.dataset.invoiceFieldSelect;
                rows.forEach(row => {
                    const input = row.querySelector('input[type=checkbox]');
                    if (!row.hidden && !input.disabled) {
                        input.checked = selection === 'all' || (selection === 'defaults' && row.hasAttribute('data-invoice-field-default'));
                    }
                });
                updateCount();
            });
        });
        picker.addEventListener('change', updateCount);
        search.addEventListener('input', filter);
        filter();
    }
    function start() {
        document.querySelectorAll('[data-invoice-field-picker]').forEach(initialize);
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
    else start();
})();
