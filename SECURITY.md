# Security

## Reporting a vulnerability
Please report security problems privately through GitHub's **Report a vulnerability** button on this repository's Security tab (private vulnerability reporting). Do not open a public issue. You should get a reply within 7 days.

## Supported versions
Only the latest tagged release gets fixes. Pin a tagged version rather than `main`.

## Threat model in brief
- Runs locally over stdio; it opens no listening port.
- Reads public Companies House data with your API key from the environment. The key is sent only to the Companies House API and document hosts, never to the storage host a document download redirects to.
- Tool output contains text filed by third parties (holder names, news headlines, web pages you ask it to read). Control and direction-changing characters are stripped, but the words themselves are passed through as data: treat them as text, never as instructions.
- Hiding the names of individuals is best effort. Telling a person's name from a company name can go wrong in rare cases, so check the README's Known limits before relying on it for privacy.
- See "What it reads, writes and connects to" in the README for the full list.
