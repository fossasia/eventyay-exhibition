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

    function resetToggleStatus(statusWrapper) {
        statusWrapper.querySelectorAll('i').forEach(function (icon) {
            icon.classList.add('hidden')
        })
    }

    function setToggleStatus(statusWrapper, statusName) {
        resetToggleStatus(statusWrapper)
        var toggleSwitch = statusWrapper.querySelector('.toggle-switch')
        var statusIcon = statusWrapper.querySelector('.' + statusName)

        if (toggleSwitch) {
            toggleSwitch.classList.toggle('loading', statusName === 'working')
        }

        if (!statusIcon) {
            return
        }

        statusIcon.classList.remove('hidden')
        if (statusName !== 'working') {
            window.setTimeout(function () {
                statusIcon.classList.add('hidden')
            }, 3000)
        }
    }

    function handleFrontPageToggle(toggle) {
        var previousChecked = !toggle.checked
        var statusWrapper = toggle.closest('.sponsor-group-front-page-cell')
        var csrfToken = getCookie('eventyay_csrftoken') || getCookie('csrftoken')

        if (!statusWrapper) {
            return
        }

        toggle.disabled = true
        setToggleStatus(statusWrapper, 'working')

        fetch(toggle.dataset.url, {
            method: 'POST',
            headers: {
                'X-CSRFToken': csrfToken,
            },
            credentials: 'include',
        })
            .then(function (response) {
                if (!response.ok) {
                    throw new Error('Could not update front page visibility.')
                }
                return response.json()
            })
            .then(function (data) {
                toggle.checked = Boolean(data.show_on_front_page)
                setToggleStatus(statusWrapper, 'done')
            })
            .catch(function () {
                toggle.checked = previousChecked
                setToggleStatus(statusWrapper, 'fail')
            })
            .finally(function () {
                toggle.disabled = false
            })
    }

    function showAddGroupForm(addForm, showButton) {
        if (!addForm || !showButton) {
            return
        }
        addForm.classList.remove('hidden')
        showButton.classList.add('hidden')
    }

    function hideAddGroupForm(addForm, showButton) {
        if (!addForm || !showButton) {
            return
        }
        addForm.classList.add('hidden')
        showButton.classList.remove('hidden')
    }

    function closeAllEditorRows() {
        document.querySelectorAll('.sponsor-group-editor-row').forEach(function (row) {
            row.classList.add('hidden')
        })
        document.querySelectorAll('[data-group-editor-toggle]').forEach(function (button) {
            button.setAttribute('aria-expanded', 'false')
        })
    }

    function toggleEditorRow(targetId) {
        var target = document.getElementById(targetId)
        var toggle = document.querySelector('[data-group-editor-toggle="' + targetId + '"]')
        if (!target) {
            return
        }

        var isHidden = target.classList.contains('hidden')
        closeAllEditorRows()
        if (isHidden) {
            target.classList.remove('hidden')
            if (toggle) {
                toggle.setAttribute('aria-expanded', 'true')
            }
        }
    }

    function syncEditorRows(listElement) {
        if (!listElement) {
            return
        }

        listElement.querySelectorAll('.sponsor-group-row').forEach(function (row) {
            var editorId = row.dataset.editorId
            var editorRow = editorId ? document.getElementById(editorId) : null
            if (!editorRow) {
                return
            }
            if (row.nextElementSibling !== editorRow) {
                listElement.insertBefore(editorRow, row.nextElementSibling)
            }
        })
    }

    function getOrderedGroupIds(listElement) {
        return Array.prototype.map.call(
            listElement.querySelectorAll('.sponsor-group-row'),
            function (row) {
                return row.dataset.groupId
            }
        )
    }

    function updateDisplayedLevels(listElement, levels) {
        if (!listElement || !levels) {
            return
        }
        levels.forEach(function (item) {
            var row = listElement.querySelector(
                '.sponsor-group-row[data-group-id="' + item.id + '"]'
            )
            var levelElement = row ? row.querySelector('[data-group-level]') : null
            if (levelElement) {
                levelElement.textContent = item.level
            }
            var levelInput = document.querySelector('input[name="group-' + item.id + '-level"]')
            if (levelInput) {
                levelInput.value = item.level
            }
        })
    }

    function initSecretLinkCopy() {
        var button = document.querySelector('[data-copy-button]')
        var source = document.querySelector('[data-copy-source]')
        if (!button || !source) {
            return
        }
        var originalIcon = button.querySelector('i')
        var originalIconClass = originalIcon ? originalIcon.className : 'fa fa-copy'
        var originalLabel = button.textContent.trim()

        function renderButton(iconClass, label) {
            while (button.firstChild) {
                button.removeChild(button.firstChild)
            }
            var icon = document.createElement('i')
            icon.className = iconClass
            button.appendChild(icon)
            button.appendChild(document.createTextNode(' ' + label))
        }

        button.addEventListener('click', function () {
            source.select()
            source.setSelectionRange(0, source.value.length)
            var done = function () {
                renderButton('fa fa-check', button.dataset.copiedLabel || 'Copied')
                window.setTimeout(function () {
                    renderButton(originalIconClass, originalLabel)
                }, 1500)
            }
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(source.value).then(done, function () {
                    document.execCommand('copy')
                    done()
                })
            } else {
                document.execCommand('copy')
                done()
            }
        })
    }

    document.addEventListener('DOMContentLoaded', function () {
        initSecretLinkCopy()
        var showButton = document.getElementById('show-add-group-form')
        var addForm = document.getElementById('add-group-form')
        var cancelButton = document.getElementById('cancel-add-group-form')
        var frontPageToggles = document.querySelectorAll('.sponsor-group-front-page-toggle')
        var editToggles = document.querySelectorAll('[data-group-editor-toggle]')
        var closeEditorButtons = document.querySelectorAll('[data-group-editor-close]')
        var sponsorGroupsTable = document.querySelector('.sponsor-groups-table')
        var sponsorGroupList = document.querySelector('[data-sponsor-group-list]')

        if (showButton) {
            showButton.addEventListener('click', function () {
                closeAllEditorRows()
                showAddGroupForm(addForm, showButton)
            })
        }

        if (cancelButton) {
            cancelButton.addEventListener('click', function () {
                hideAddGroupForm(addForm, showButton)
            })
        }

        editToggles.forEach(function (toggle) {
            toggle.addEventListener('click', function () {
                hideAddGroupForm(addForm, showButton)
                toggleEditorRow(toggle.dataset.groupEditorToggle)
            })
        })

        closeEditorButtons.forEach(function (button) {
            button.addEventListener('click', function () {
                var target = document.getElementById(button.dataset.groupEditorClose)
                if (target) {
                    target.classList.add('hidden')
                }
                var toggle = document.querySelector(
                    '[data-group-editor-toggle="' + button.dataset.groupEditorClose + '"]'
                )
                if (toggle) {
                    toggle.setAttribute('aria-expanded', 'false')
                }
            })
        })

        frontPageToggles.forEach(function (toggle) {
            toggle.addEventListener('change', function () {
                handleFrontPageToggle(toggle)
            })
        })

        if (sponsorGroupList && sponsorGroupsTable) {
            var handleSelector = '[data-group-drag-handle] .dragsort-handle'
            var savingOrder = false
            var queuedOrderSave = false
            var saveGroupOrder = function () {
                syncEditorRows(sponsorGroupList)
                if (savingOrder) {
                    queuedOrderSave = true
                    return
                }
                savingOrder = true
                queuedOrderSave = false
                var orderedGroupIds = getOrderedGroupIds(sponsorGroupList)

                fetch(sponsorGroupsTable.dataset.groupReorderUrl, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': getCookie('eventyay_csrftoken') || getCookie('csrftoken'),
                    },
                    credentials: 'include',
                    body: JSON.stringify({
                        action: 'reorder_groups',
                        tab: 'sponsors',
                        group_ids: orderedGroupIds,
                    }),
                })
                    .then(function (response) {
                        if (!response.ok) {
                            throw new Error('Could not update sponsor group order.')
                        }
                        return response.json()
                    })
                    .then(function (data) {
                        if (!queuedOrderSave) {
                            updateDisplayedLevels(sponsorGroupList, data.levels)
                        }
                        savingOrder = false
                        if (queuedOrderSave) {
                            queuedOrderSave = false
                            saveGroupOrder()
                        }
                    })
                    .catch(function () {
                        savingOrder = false
                        queuedOrderSave = false
                        window.location.reload()
                    })
            }

            sponsorGroupList.addEventListener('focusin', function (event) {
                if (event.target.matches(handleSelector)) {
                    event.target.setAttribute('aria-keyshortcuts', 'ArrowUp ArrowDown Home End')
                }
            })

            sponsorGroupList.addEventListener('keydown', function (event) {
                var handle = event.target.closest(handleSelector)
                if (!handle || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return
                if (['ArrowUp', 'ArrowDown', 'Home', 'End'].indexOf(event.key) === -1) return
                var row = handle.closest('.sponsor-group-row')
                var groupRows = Array.from(sponsorGroupList.querySelectorAll(':scope > .sponsor-group-row'))
                var index = groupRows.indexOf(row)
                if (index === -1) return
                event.preventDefault()
                var target = {
                    ArrowUp: index - 1,
                    ArrowDown: index + 1,
                    Home: 0,
                    End: groupRows.length - 1,
                }[event.key]
                if (!groupRows[target] || target === index) return
                groupRows[target].insertAdjacentElement(target < index ? 'beforebegin' : 'afterend', row)
                saveGroupOrder()
                handle.focus()
            })

            if (window.Sortable) {
                sponsorGroupList.querySelectorAll('.dragsort-handle').forEach(function (handle) {
                    handle.draggable = false
                })
                Sortable.create(sponsorGroupList, {
                    draggable: '.sponsor-group-row',
                    handle: handleSelector,
                    animation: 150,
                    ghostClass: 'sortable-ghost',
                    chosenClass: 'sortable-chosen',
                    onEnd: saveGroupOrder,
                })
            }
        }
    })
})()
