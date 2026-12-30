// Run this interaction regression with Node's built-in test runner:
// node --test tests/test_invoice_fields_picker.js
const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {test} = require("node:test");
const {runInNewContext} = require("node:vm");

function element(props = {}) {
    const listeners = {};
    return {
        hidden: false,
        textContent: "",
        value: "",
        disabled: false,
        ...props,
        addEventListener(name, callback) { listeners[name] = callback; },
        fire(name) { listeners[name]?.(); },
    };
}

test("filter-aware invoice field selection preserves fields outside search", () => {
    const row = (value, title, defaultField = false) => {
        const input = {value, checked: false, disabled: false};
        return element({
            textContent: title,
            input,
            querySelector: () => input,
            hasAttribute: name => name === "data-invoice-field-default" && defaultField,
        });
    };
    const name = row("event.name", "Event name", true);
    const date = row("event.date", "Event date", true);
    const custom = row("question:1", "Internal notes");
    const rows = [name, date, custom];
    const group = entries => element({querySelectorAll: () => entries});
    const button = (selection, globalLabel, matchingLabel) =>
        element({dataset: {invoiceFieldSelect: selection, globalLabel, matchingLabel}});
    const defaults = button("defaults", "Select defaults", "Select matching defaults");
    const all = button("all", "Select all fields (including custom)", "Select matching fields");
    const none = button("none", "Deselect all", "Deselect matching fields");
    const tools = element({hidden: true});
    const search = element();
    const count = element();
    const hiddenSummary = element({hidden: true});
    const hiddenCount = element();
    const empty = element({hidden: true});
    const selectors = {
        "[data-invoice-field-tools]": tools,
        "[data-invoice-field-search]": search,
        "[data-invoice-field-count]": count,
        "[data-invoice-field-empty]": empty,
        "[data-invoice-field-hidden-summary]": hiddenSummary,
        "[data-invoice-field-hidden-count]": hiddenCount,
    };
    const picker = element({
        querySelector: selector => selectors[selector],
        querySelectorAll: selector => ({
            "[data-invoice-field-option]": rows,
            "[data-invoice-field-group]": [group([name, date]), group([custom])],
            "[data-invoice-field-select]": [defaults, all, none],
        })[selector],
    });
    const script = readFileSync(join(__dirname, "../exhibition/static/exhibition/js/invoice-fields.js"), "utf8");
    runInNewContext(script, {
        document: {readyState: "complete", querySelectorAll: () => [picker]},
    });
    const filter = value => { search.value = value; search.fire("input"); };
    const selected = () => rows.filter(item => item.input.checked).map(item => item.input.value);
    filter("event");
    assert.equal(all.textContent, "Select matching fields");
    all.fire("click");
    assert.deepEqual(selected(), ["event.name", "event.date"]);
    filter("notes");
    all.fire("click");
    assert.deepEqual(selected(), ["event.name", "event.date", "question:1"]);
    assert.equal(hiddenCount.textContent, "2");
    assert.equal(hiddenSummary.hidden, false);
    none.fire("click");
    assert.deepEqual(selected(), ["event.name", "event.date"]);
    filter("no matches");
    assert.equal(all.disabled, true);
    assert.equal(empty.hidden, false);
    filter("");
    assert.equal(all.textContent, "Select all fields (including custom)");
    assert.equal(hiddenSummary.hidden, true);
    none.fire("click");
    assert.deepEqual(selected(), []);
});
