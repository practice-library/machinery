# Changelog

## Unreleased

- JSON sources also match quotes in decoded string values, without joining separate values. Existing raw-text quotes and report hashes are preserved; malformed or ambiguous JSON sources (including duplicate keys and non-JSON constants) are unreadable.
