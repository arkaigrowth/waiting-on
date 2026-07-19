# Security Model

waiting-on is intentionally not a Gmail credential holder.

## Secrets

- Gmail OAuth tokens stay in Gmail_multi.
- waiting-on does not define token, secret, password, or credential columns.
- The SQLite database is created with private user permissions where the OS allows it.

## Email Bodies

waiting-on stores snippets and evidence strings, not full conversations. Set
`store_body_snippets = false` in config for an even stricter local ledger.

## Images And Attachments

Refresh records attachment metadata only:

- attachment id
- filename
- MIME type
- size
- whether the MIME type is an image

It does not fetch remote images, run OCR, store image binaries, or write
quarantine paths. Attachment download remains a Gmail_multi capability.

## Sending

waiting-on has no send command and does not call Gmail_multi send tools.
Draft creation is explicit and uses `gmail_create_draft` only.
