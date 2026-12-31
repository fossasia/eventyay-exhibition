const FILTER_FIELDS = ['states', 'organization_type', 'sponsor_group', 'organizations']
const COUNT_DEBOUNCE_MS = 250
const FETCH_TIMEOUT_MS = 10000

const filterQuery = (form, { countOnly = false } = {}) => {
    const params = new URLSearchParams()
    new FormData(form).forEach((value, name) => {
        if (FILTER_FIELDS.includes(name) && value) {
            params.append(name, value)
        }
    })
    if (countOnly) {
        params.set('count_only', '1')
    }
    return params.toString()
}

const fetchRecipients = async (url, form, { countOnly = false } = {}) => {
    const query = filterQuery(form, { countOnly })
    const requestUrl = query ? `${url}?${query}` : url
    const controller = typeof AbortController === 'function' ? new AbortController() : null
    const timeoutId = controller ? window.setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS) : null
    try {
        const response = await fetch(requestUrl, {
            headers: { Accept: 'application/json' },
            credentials: 'same-origin',
            ...(controller ? { signal: controller.signal } : {}),
        })
        if (!response.ok) {
            throw new Error(`Recipient preview returned ${response.status}`)
        }
        return await response.json()
    } finally {
        if (timeoutId !== null) {
            window.clearTimeout(timeoutId)
        }
    }
}

const renderCount = (badge, count) => {
    badge.setAttribute('aria-busy', 'false')
    if (!Number.isInteger(count) || count < 0) {
        badge.hidden = true
        return
    }
    if (count === 0) {
        badge.textContent = badge.dataset.noneLabel
    } else if (count === 1) {
        badge.textContent = badge.dataset.oneLabel
    } else {
        badge.textContent = badge.dataset.manyLabel.replace('{count}', count)
    }
    badge.hidden = false
}

const showMessage = (body, text, failed = false) => {
    const message = document.createElement('p')
    message.className = failed ? 'text-danger' : 'text-muted'
    message.textContent = text
    body.replaceChildren(message)
}

const renderRecipients = (body, recipients) => {
    const listData = Array.isArray(recipients) ? recipients : []
    if (!listData.length) {
        showMessage(body, body.dataset.emptyLabel)
        return
    }
    const list = document.createElement('ul')
    list.className = 'recipient-dialog-list'
    listData.forEach((recipient) => {
        const item = document.createElement('li')
        const name = document.createElement('strong')
        name.textContent = recipient.name
        const email = document.createElement('span')
        email.className = 'recipient-dialog-email'
        email.textContent = recipient.email || body.dataset.hiddenEmailLabel
        item.append(name, email)
        list.append(item)
    })
    body.replaceChildren(list)
}

const clearMultiSelect = (container) => {
    if (!container) return
    container.querySelectorAll('[data-session-select]').forEach((widget) => {
        const clearAll = widget.querySelector('[data-session-deselect-all]')
        if (clearAll) {
            clearAll.click()
            return
        }
        widget.querySelectorAll('input[type="checkbox"]:checked').forEach((box) => {
            box.checked = false
            box.dispatchEvent(new Event('change', { bubbles: true }))
        })
    })
}

const clearFilters = (form) => {
    const organizations = form.querySelector('[data-compose-organizations]')
    const filters = form.querySelector('[data-compose-filters]')
    // Clear organizations first so compose-recipients.js removes the overridden/inert state on filters.
    clearMultiSelect(organizations)
    clearMultiSelect(filters)
    if (filters) {
        filters.querySelectorAll('select').forEach((select) => {
            if (select.value !== '') {
                select.value = ''
                select.dispatchEvent(new Event('change', { bubbles: true }))
            }
        })
    }
}

const init = () => {
    const trigger = document.querySelector('#show-recipient-list')
    const badge = document.querySelector('#recipient-count')
    const dialog = document.querySelector('#recipient-list-dialog')
    const body = document.querySelector('#recipient-list-body')
    if (!trigger || !badge || !dialog || !body) return

    const canShowDialog = typeof dialog.showModal === 'function'
    if (!canShowDialog) {
        trigger.hidden = true
    }

    const form = trigger.closest('form')
    const url = trigger.dataset.recipientsUrl
    if (!form || !url) return

    let latestCountRequest = 0
    let latestListRequest = 0
    let countTimer = null
    let lastTrigger = null

    const closeDialog = () => {
        if (dialog.open && typeof dialog.close === 'function') {
            dialog.close()
        }
    }

    const invalidateRequests = () => {
        latestCountRequest += 1
        latestListRequest += 1
    }

    const refreshCount = async () => {
        const request = (latestCountRequest += 1)
        badge.setAttribute('aria-busy', 'true')
        try {
            const data = await fetchRecipients(url, form, { countOnly: true })
            if (request !== latestCountRequest) return
            renderCount(badge, data.count)
        } catch (error) {
            if (request !== latestCountRequest) return
            console.error('Could not refresh the compose recipient count', url, error)
            badge.setAttribute('aria-busy', 'false')
            badge.hidden = true
        }
    }

    const scheduleCountRefresh = (delay = COUNT_DEBOUNCE_MS) => {
        window.clearTimeout(countTimer)
        countTimer = window.setTimeout(refreshCount, delay)
    }

    if (canShowDialog) {
        trigger.addEventListener('click', async () => {
            lastTrigger = trigger
            window.clearTimeout(countTimer)
            latestCountRequest += 1
            body.setAttribute('aria-busy', 'true')
            showMessage(body, body.dataset.loadingLabel)
            if (!dialog.open) {
                dialog.showModal()
            }
            const request = (latestListRequest += 1)
            try {
                const data = await fetchRecipients(url, form)
                if (request !== latestListRequest) return
                renderCount(badge, data.count)
                if (dialog.open) {
                    renderRecipients(body, data.recipients)
                }
            } catch (error) {
                if (request !== latestListRequest) return
                console.error('Loading the compose recipient preview failed', url, error)
                badge.setAttribute('aria-busy', 'false')
                badge.hidden = true
                if (dialog.open) {
                    showMessage(body, body.dataset.errorLabel, true)
                }
            } finally {
                if (request === latestListRequest) {
                    body.setAttribute('aria-busy', 'false')
                }
            }
        })

        dialog.querySelectorAll('[data-recipient-close]').forEach((button) => {
            button.addEventListener('click', closeDialog)
        })

        let pointerStartedOnBackdrop = false

        dialog.addEventListener('mousedown', (event) => {
            pointerStartedOnBackdrop = event.target === dialog
        })

        dialog.addEventListener('click', (event) => {
            const shouldClose = pointerStartedOnBackdrop && event.target === dialog
            pointerStartedOnBackdrop = false
            if (shouldClose) {
                closeDialog()
            }
        })

        dialog.addEventListener('close', () => {
            pointerStartedOnBackdrop = false
            if (lastTrigger && typeof lastTrigger.focus === 'function') {
                lastTrigger.focus()
            }
            lastTrigger = null
        })
    }

    const clearButton = document.querySelector('#clear-filters')
    if (clearButton) {
        clearButton.addEventListener('click', () => {
            clearFilters(form)
            invalidateRequests()
            badge.setAttribute('aria-busy', 'true')
            scheduleCountRefresh(0)
        })
    }

    form.addEventListener('change', (event) => {
        if (FILTER_FIELDS.includes(event.target?.name)) {
            invalidateRequests()
            badge.setAttribute('aria-busy', 'true')
            scheduleCountRefresh()
        }
    })

    refreshCount()
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init)
} else {
    init()
}
