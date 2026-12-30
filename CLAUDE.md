# Working rules for this repo

NEONTUNE is a **public** project. Whatever ships here is installed by strangers on
networks we have never seen. Judge every change against that, not against the machine
it was developed on.

## No user-specific values anywhere in the code

Do not let a personal environment become a default. This repo has shipped the author's
own LAN address as a fallback in roughly a dozen places — a `DEFAULT_*` constant,
`os.environ.get` fallbacks, `compose.yaml` environment defaults, nginx `proxy_pass`
targets, and the docs. It works here and is wrong for everyone else.

Rules:

- **Internal service-to-service URLs** → use the compose service name
  (for example `http://neon-core:4533`). Docker's embedded DNS resolves those inside
  the network, so they are correct wherever the stack is installed.
- **A URL that a browser will follow** → never a docker hostname. A browser has no
  Docker resolver, so `http://neontune:8082/` is a dead link. Derive it from the
  request's `Host` header, take it from configuration, or leave it empty and hide the
  link (an empty value is already valid).
- Never put private IPs, internal hostnames, personal ports, filesystem paths or
  usernames into defaults, examples, or documentation.

## When auditing, look for author-specific values — not only secrets

A secret scanner will not find a hardcoded LAN IP, and a security review tends to treat
"the Core's default client URL is that address" as an incidental remark inside a
transport finding rather than as a defect in its own right. In a public repository,
"this default is only correct on the developer's own machine" **is** the finding.
Call it out as its own item, with the list of every affected site.

Test for it the same way you would test for a leaked credential: grep the shipped code
for private address ranges, `localhost`, internal hostnames and personal paths, and
treat any hit in a default as a bug.

## Before claiming a change is done

- Run the full test suite and report the count.
- Say plainly what you could not verify, instead of implying it works.
- Keep the build marker in step: `VERSION` in `sw.js` and `NEONTUNE_BUILD` in
  `index.html` must match.
- Do not push or tag; report the commits and let the operator review them.
