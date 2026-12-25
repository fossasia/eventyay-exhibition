(function () {
    function getCookie(name) {
        var cookieValue = null
        if (document.cookie && document.cookie !== '') {
            var cookies = document.cookie.split(';')
            for (var index = 0; index < cookies.length; index++) {
                var cookie = cookies[index].trim()
                if (cookie.substring(0, name.length + 1) === name + '=') {
                    cookieValue = decodeURIComponent(cookie.substring(name.length + 1))
                    break
                }
            }
        }
        return cookieValue
    }

    function init() {
        var container = document.querySelector('[data-request-list]')
        if (!container) {
            return
        }

        var actionUrl = container.dataset.requestActionsUrl
        var csrfToken = getCookie('eventyay_csrftoken') || getCookie('csrftoken')
        var feedback = document.querySelector('[data-request-feedback]')
        var i18nEl = document.querySelector('[data-request-i18n]')
        var i18n = i18nEl ? i18nEl.dataset : {}

        var selectAll = container.querySelector('[data-request-select-all]')
        var bulkButtons = container.querySelectorAll('[data-request-bulk]')
        var countLabel = container.querySelector('[data-request-selected-count]')
        var bulkBar = container.querySelector('.request-bulk-bar')
        var bulkHint = container.querySelector('[data-request-bulk-hint]')
        var bulkReasons = bulkBar ? bulkBar.dataset : {}
        var store = window.ExhibitionSelection.create({ scope: container })

        function selectableIds() {
            return (
                store.available() ||
                checkboxes().map(function (box) {
                    return box.value
                })
            )
        }

        function allResultsSelected() {
            var selectable = selectableIds().length
            return selectable > 0 && store.size() === selectable
        }

        function filterParams() {
            var params = new URLSearchParams(window.location.search)
            params.delete('page')
            params.delete('page_size')
            return params
        }

        var actionConfig = {
            approve: { cls: 'request-action-approve', label: i18n.labelApprove },
            confirm: { cls: 'request-action-confirm', label: i18n.labelConfirm },
            unconfirm: { cls: 'request-action-unconfirm', label: i18n.labelUnconfirm },
            reject: { cls: 'request-action-reject', label: i18n.labelReject },
            withdraw: { cls: 'request-action-withdraw', label: i18n.labelWithdraw },
            reopen: { cls: 'request-action-reopen', label: i18n.labelReopen },
        }

        function checkboxes() {
            return Array.prototype.slice.call(container.querySelectorAll('[data-request-checkbox]'))
        }

        function metaFor(box) {
            return {
                actions: (box.dataset.requestBulkActions || '').split(' ').filter(Boolean),
            }
        }

        function metaLookup() {
            var known = {}
            checkboxes().forEach(function (box) {
                known[box.value] = metaFor(box)
            })
            return function (code) {
                return known[code] || null
            }
        }

        function refreshMeta() {
            checkboxes().forEach(function (box) {
                if (store.has(box.value)) {
                    store.add(box.value, metaFor(box))
                }
            })
        }

        function eligibleFor(action) {
            return store.ids().filter(function (code) {
                var meta = store.meta(code)
                return !!meta && (meta.actions || []).indexOf(action) !== -1
            })
        }

        function selectedCodes(action) {
            return eligibleFor(action)
        }

        function capitalize(word) {
            return word.charAt(0).toUpperCase() + word.slice(1)
        }

        function refreshSelection() {
            checkboxes().forEach(function (box) {
                box.checked = store.has(box.value)
            })
            var count = store.size()
            var acrossPages = allResultsSelected()
            var hints = []
            bulkButtons.forEach(function (button) {
                var action = button.dataset.requestBulk
                var eligible = acrossPages ? count : eligibleFor(action).length
                button.disabled = eligible === 0
                if (!count) {
                    button.title = bulkReasons.requestReasonNone || ''
                } else if (!eligible) {
                    button.title = bulkReasons['requestReason' + capitalize(action)] || ''
                } else {
                    button.removeAttribute('title')
                    var skipped = acrossPages ? 0 : count - eligible
                    var template = bulkReasons['requestSkip' + capitalize(action)]
                    if (skipped > 0 && template) {
                        hints.push(template.replace('{count}', skipped))
                    }
                }
            })
            if (bulkHint) {
                bulkHint.textContent = hints.join(' ')
                bulkHint.hidden = hints.length === 0
            }
            if (countLabel) {
                countLabel.textContent = count ? count + ' ' + (i18n.selected || '') : ''
            }
            if (selectAll) {
                selectAll.checked = acrossPages
                selectAll.indeterminate = count > 0 && !acrossPages
            }
        }

        function showFeedback(ok, message) {
            if (!feedback) {
                return
            }
            feedback.innerHTML = ''
            var alert = document.createElement('div')
            alert.className = 'alert ' + (ok ? 'alert-success' : 'alert-danger')
            alert.textContent = message
            feedback.appendChild(alert)
        }

        function rebuildActions(row, result) {
            var select = row.querySelector('[data-request-state-select]')
            if (!select) {
                return
            }
            select.innerHTML = ''
            var state = new Option(result.state_display, '', true, true)
            state.setAttribute('data-request-state', '')
            select.appendChild(state)
            select.dataset.current = result.state
            ;(result.actions || []).forEach(function (action) {
                var config = actionConfig[action]
                if (config) {
                    var option = new Option(config.label || '', action)
                    option.className = config.cls
                    option.setAttribute('data-request-action', action)
                    select.appendChild(option)
                }
            })
            select.disabled = select.options.length === 1
        }

        function rebuildCheckbox(row, result) {
            var box = row.querySelector('[data-request-checkbox]')
            if (!box) {
                return
            }
            box.checked = false
            store.remove(box.value)
            box.setAttribute('data-request-bulk-actions', (result.bulk_actions || []).join(' '))
        }

        function updateRow(result) {
            var row = container.querySelector('[data-request-row="' + result.code + '"]')
            if (!row) {
                return
            }
            var stateCell = row.querySelector('[data-request-state]')
            if (stateCell) {
                stateCell.textContent = result.state_display
            }
            var stateContainer = row.querySelector('.request-state-cell')
            if (stateContainer) {
                stateContainer.dataset.requestStateValue = result.state
            }
            rebuildActions(row, result)
            rebuildCheckbox(row, result)
        }

        function setBusy(busy) {
            bulkButtons.forEach(function (button) {
                var pending = allResultsSelected()
                    ? store.size() === 0
                    : selectedCodes(button.dataset.requestBulk).length === 0
                button.disabled = busy || pending
            })
            container.querySelectorAll('[data-request-state-select]').forEach(function (select) {
                select.disabled = busy || select.options.length === 1
            })
        }

        function submitAction(action, codes, acrossPages) {
            if (!acrossPages && !codes.length) {
                return
            }
            setBusy(true)
            var body = new URLSearchParams()
            body.append('action', action)
            if (acrossPages) {
                body.append('all', '1')
                filterParams().forEach(function (value, key) {
                    body.append(key, value)
                })
            } else {
                codes.forEach(function (code) {
                    body.append('exhibition_request', code)
                })
            }
            fetch(actionUrl, {
                method: 'POST',
                headers: {
                    'X-CSRFToken': csrfToken,
                    'X-Requested-With': 'XMLHttpRequest',
                },
                credentials: 'include',
                body: body,
            })
                .then(function (response) {
                    return response.json().then(function (data) {
                        return { ok: response.ok, data: data }
                    })
                })
                .then(function (payload) {
                    if (payload.ok && payload.data.ok) {
                        if (acrossPages) {
                            store.clear()
                        } else {
                            codes.forEach(function (code) {
                                store.remove(code)
                            })
                        }
                        var stateFilter = filterParams().get('state')
                        var leftFilter = stateFilter && payload.data.results.some(function (result) {
                            return result.state !== stateFilter
                        })
                        if (payload.data.reload || leftFilter) {
                            return refreshResults(payload.data.message)
                        }
                        payload.data.results.forEach(updateRow)
                        showFeedback(true, payload.data.message)
                    } else {
                        showFeedback(false, payload.data.message || i18n.error)
                    }
                })
                .catch(function () {
                    showFeedback(false, i18n.error)
                })
                .finally(function () {
                    setBusy(false)
                    refreshSelection()
                })
        }

        function confirmFor(action, isBulk, acrossPages) {
            if (isBulk) {
                if (action === 'approve') {
                    return acrossPages ? i18n.confirmApproveAll : i18n.confirmApprove
                }
                if (action === 'reject') {
                    return acrossPages ? i18n.confirmRejectAll : i18n.confirmReject
                }
                return null
            }
            if (action === 'reject') {
                return i18n.confirmRejectOne
            }
            if (action === 'confirm') {
                return i18n.confirmConfirmOne
            }
            if (action === 'unconfirm') {
                return i18n.confirmUnconfirmOne
            }
            if (action === 'withdraw') {
                return i18n.confirmWithdrawOne
            }
            if (action === 'reopen') {
                return i18n.confirmReopenOne
            }
            return null
        }

        function confirmClassFor(action) {
            if (action === 'approve' || action === 'confirm') {
                return 'btn-success'
            }
            if (action === 'reopen' || action === 'unconfirm') {
                return 'btn-primary'
            }
            return 'btn-danger'
        }

        function requestConfirmation(action, message) {
            if (!message) {
                return Promise.resolve(true)
            }
            var options = {
                message: message,
                title: i18n.confirmTitle,
                confirmLabel: i18n.confirmLabel,
                cancelLabel: i18n.cancelLabel,
                confirmClass: confirmClassFor(action),
            }
            if (typeof window.showConfirmDialog === 'function') {
                return window.showConfirmDialog(options)
            }
            return Promise.resolve(window.confirm(message))
        }

        container.addEventListener('change', function (event) {
            var select = event.target.closest('[data-request-state-select]')
            if (!select) {
                return
            }
            var action = select.value
            select.value = ''
            if (select.disabled || !actionConfig[action]) {
                return
            }
            var code = select.dataset.requestCode
            select.disabled = true
            requestConfirmation(action, confirmFor(action, false)).then(function (confirmed) {
                if (confirmed) {
                    submitAction(action, [code])
                } else {
                    select.disabled = false
                }
            })
        })

        bulkButtons.forEach(function (button) {
            button.addEventListener('click', function () {
                var action = button.dataset.requestBulk
                var acrossPages = allResultsSelected()
                var codes = selectedCodes(action)
                if (!acrossPages && !codes.length) {
                    return
                }
                requestConfirmation(action, confirmFor(action, true, acrossPages)).then(function (confirmed) {
                    if (confirmed) {
                        submitAction(action, codes, acrossPages)
                    }
                })
            })
        })

        if (selectAll) {
            selectAll.addEventListener('change', function () {
                if (selectAll.checked) {
                    store.addAll(selectableIds(), metaLookup())
                } else {
                    store.clear()
                }
                refreshSelection()
            })
        }

        container.querySelectorAll('[data-request-download-link]').forEach(function (link) {
            link.addEventListener('click', function (event) {
                event.preventDefault()
                var params = filterParams()
                params.delete('code')
                params.set('download', 'yes')
                params.set('_format', new URLSearchParams(link.search).get('_format'))
                if (store.size() && !allResultsSelected()) {
                    store.ids().forEach(function (code) {
                        params.append('code', code)
                    })
                }
                window.location.href = window.location.pathname + '?' + params.toString()
            })
        })

        container.addEventListener('change', function (event) {
            if (event.target.matches('[data-request-checkbox]')) {
                store.toggle(event.target.value, event.target.checked, metaFor(event.target))
                refreshSelection()
            }
        })

        refreshMeta()
        refreshSelection()
    }

    function announce(message) {
        var feedback = document.querySelector('[data-request-feedback]')
        if (!feedback || !message) {
            return
        }
        feedback.innerHTML = ''
        var alert = document.createElement('div')
        alert.className = 'alert alert-success'
        alert.textContent = message
        feedback.appendChild(alert)
    }

    var refreshGeneration = 0

    async function refreshResults(message) {
        var region = document.querySelector('[data-ajax-results-region]')
        if (!region) {
            window.location.reload()
            return
        }
        var generation = ++refreshGeneration
        region.style.opacity = '0.5'
        var url = new URL(window.location.href)
        var options = {
            credentials: 'same-origin',
            headers: { 'X-Requested-With': 'XMLHttpRequest' },
        }
        try {
            var response = await fetch(url, options)
            if (response.status === 404 && url.searchParams.has('page')) {
                url.searchParams.delete('page')
                response = await fetch(url, options)
            }
            if (!response.ok) {
                throw new Error('Could not refresh exhibition requests (' + response.status + ')')
            }
            var fresh = new DOMParser()
                .parseFromString(await response.text(), 'text/html')
                .querySelector('[data-ajax-results-region]')
            if (generation !== refreshGeneration || !region.isConnected) return
            if (!fresh) {
                window.location.assign(url)
                return
            }
            if (url.href !== window.location.href) {
                window.history.replaceState(window.history.state, '', url)
            }
            region.replaceWith(fresh)
            fresh.dispatchEvent(
                new CustomEvent('eventyay:ajax-results-replaced', { bubbles: true, detail: { container: fresh } })
            )
            announce(message)
        } catch (error) {
            console.error('Could not refresh the exhibition requests list:', error)
            if (generation === refreshGeneration && region.isConnected) window.location.assign(url)
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init)
    } else {
        init()
    }
    document.addEventListener('eventyay:ajax-results-replaced', init)
})()
