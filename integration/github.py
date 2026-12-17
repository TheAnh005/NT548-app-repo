"""GitHub App installation-token client for immutable intent and promotion PRs."""
import json
import re
from .clients import APIError, HTTPS

FORK_CONFIG_REPOSITORY = "TheAnh005/NT548-config-repo"
FORK_CONFIG_URL = f"https://github.com/{FORK_CONFIG_REPOSITORY}.git"


class PullRequests:
    def __init__(self, repository, token, *, client=None, base="main"):
        if not isinstance(repository, str) or repository.casefold() != FORK_CONFIG_REPOSITORY.casefold() or base != "main":
            raise ValueError("GitOps writes require the approved personal config fork and main base")
        if not token:
            raise ValueError("scoped GitHub App installation token is required")
        self.repository = FORK_CONFIG_REPOSITORY
        self.api = client or HTTPS("https://api.github.com", token=token)
        self.base = base

    def request(self, path, **options):
        return self.api.request(f"/repos/{self.repository}" + path, **options)

    def submit(self, ticket, base_sha, files, *, promotion=False):
        if not re.fullmatch(r"[a-f0-9]{64}", ticket) or not re.fullmatch(r"[a-f0-9]{40}", base_sha) or not files:
            raise ValueError("invalid contribution identity")
        pattern = (r"promoted/[a-z0-9-]+/[a-z0-9-]+\.json" if promotion
                   else rf"intents/{ticket}\.json")
        if any(not re.fullmatch(pattern, path) for path in files):
            raise ValueError("GitHub App write is outside the allowed subtree")
        if not promotion and next(iter(files.values()))["plan_id"] != ticket:
            raise ValueError("intent path and plan identity differ")
        branch = ("promote/" if promotion else "intent/") + ticket
        try:
            head = self.request("/git/ref/heads/" + branch)["object"]["sha"]
        except APIError as error:
            if error.status != 404:
                raise
            head = None
        if head is None and self.request("/git/ref/heads/main")["object"]["sha"] != base_sha:
            raise ValueError("new PR requires exact current base")
        base = self.request("/git/commits/" + base_sha)
        tree = self.request("/git/trees", method="POST", payload={
            "base_tree": base["tree"]["sha"], "tree": [
                {"path": path, "mode": "100644", "type": "blob",
                 "content": json.dumps(payload, sort_keys=True, indent=2) + "\n"}
                for path, payload in sorted(files.items())
            ],
        })["sha"]
        if head is None:
            commit = self.request("/git/commits", method="POST", payload={
                "message": f"NT548 {branch}", "tree": tree, "parents": [base_sha],
            })["sha"]
            try:
                self.request("/git/refs", method="POST", payload={"ref": "refs/heads/" + branch, "sha": commit})
                head = commit
            except APIError as error:
                if error.status != 422:
                    raise
                head = self.request("/git/ref/heads/" + branch)["object"]["sha"]
        actual = self.request("/git/commits/" + head)
        if actual["tree"]["sha"] != tree or [obj["sha"] for obj in actual["parents"]] != [base_sha]:
            raise ValueError("existing PR branch differs from immutable candidate")
        query = {"state": "all", "base": self.base, "head": self.repository.split("/")[0] + ":" + branch}
        prior = self.request("/pulls", query=query)
        if not prior:
            try:
                prior = [self.request("/pulls", method="POST", payload={
                    "title": f"NT548 {branch}", "base": self.base, "head": branch,
                })]
            except APIError as error:
                if error.status != 422:
                    raise
                prior = self.request("/pulls", query=query)
        if len(prior) != 1 or prior[0]["head"]["sha"] != head:
            raise ValueError("ambiguous or changed GitHub PR")
        return {"number": prior[0]["number"], "head_sha": head, "url": prior[0]["html_url"]}

