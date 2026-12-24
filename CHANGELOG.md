# Changelog


## [0.5.0] - 2026-12-24

### Features

- *(emails)* Choose the signature by name
- *(signatures)* Create, update and delete signatures


## [0.4.0] - 2026-12-24

### Features

- *(calendar)* Read and create events in any calendar
- *(emails)* Add append_signature to create_draft and send_email
- *(emails)* Add ZIMBRA_APPEND_SIGNATURE server default

### Bug Fixes

- *(emails)* Keep external images in quoted originals


## [0.3.0] - 2026-12-14

### Features

- *(contacts)* Set and read how the address book files a contact (file_as)


## [0.2.0] - 2026-12-14

### Features

- *(emails)* Add date_local, the email date in the account time zone
- *(emails)* Fill reply drafts from the original and join its thread
- *(folders)* Compact folder lists, accent-insensitive folder search
- *(contacts)* Postal addresses, websites, extra emails and address books

### Bug Fixes

- *(emails)* Drop invisible preheader padding from HTML converted to text
- *(contacts)* Keep the full name in step with first and last name, move contacts
- *(emails)* Drop invisible padding from search fragments


## [0.1.1] - 2026-12-14

### Documentation

- Add the changelog and its git-cliff configuration

## [0.1.0] - 2026-12-14

### Features

- Add download_attachment tool
- *(emails)* Add mark_as_read tool and client method
- *(contacts)* Add contact management tools
- *(contacts)* Resolve folder ID to readable path
- *(drafts)* Add reply/forward support with original message inclusion
- *(emails)* Add delete_emails tool
- *(emails)* Add search_folder tool
- *(emails)* Add send_email tool with opt-in config
- *(emails)* Include original message by default in replies/forwards
- *(emails)* Harden attachment download
- *(auth)* Support two-factor authentication
- *(emails)* Support searching shared folders and their subfolders
- *(emails)* HTML bodies, HTML reply quoting, sanitising and draft updates
- *(folders)* List one level at a time with path and depth
- *(filters)* Add incoming mail filter tools
- *(filters)* Add and remove a single filter condition
- *(filters)* Place new filters and reorder them
- *(filters)* Find which filters would catch an email
- *(filters)* Structured conditions with is, recipient and any header
- *(calendar)* Create private events
- *(calendar)* Update an event you organize
- *(calendar)* Move an event to the Trash
- *(folders)* Add create_folder tool
- *(emails)* Add flag_emails tool
- *(calendar)* Create recurring events
- *(emails)* Add keep_links option to get_email

### Bug Fixes

- *(drafts)* Add sender address to SaveDraftRequest
- *(emails)* Correct attachment REST URL and keep token out of logs
- *(emails)* Reject search_emails without query or folder_id
- *(emails)* Make send_email body optional and label quoted dates as UTC
- *(security)* Harden attachments, deletion, auth and config
- *(calendar)* Read duration and recurrence from the appointment
- *(emails)* Return tag names instead of tag IDs
- *(emails)* Include recipients in search results
- *(calendar)* Store and read the event description
- *(calendar)* Read event reminders returned as lists
- *(calendar)* Reschedule events stored in UTC in the account time zone
- *(calendar)* Count reminder hours, days and weeks
- *(calendar)* Record the organizer and attendees, invite them on request
- *(emails)* Parse search dates the same way whatever the account language
- *(calendar)* Report the account as organizer of its own events

### Documentation

- Add contacts section to README
- Update README with new tools and dev section
- Update README and add AGENTS.md contribution guide
- *(emails)* Document search date operators
- *(calendar)* Document the organizer of events

### Performance

- *(emails)* Stop fetching message bodies in search_emails

### Refactor

- Clean up two-factor auth contribution

### Testing

- Set up pytest infrastructure and basic tests
- Add comprehensive tests for all client methods and tools
- *(filters)* Cover rejected inputs and hypothetical headers

[0.5.0]: https://github.com/jeremie-lesage/zimbra-mcp/compare/0.4.0...0.5.0
[0.4.0]: https://github.com/jeremie-lesage/zimbra-mcp/compare/0.3.0...0.4.0
[0.3.0]: https://github.com/jeremie-lesage/zimbra-mcp/compare/0.2.0...0.3.0
[0.2.0]: https://github.com/jeremie-lesage/zimbra-mcp/compare/0.1.1...0.2.0
[0.1.1]: https://github.com/jeremie-lesage/zimbra-mcp/compare/0.1.0...0.1.1
[0.1.0]: https://github.com/jeremie-lesage/zimbra-mcp/tree/0.1.0

