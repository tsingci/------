"""Browser regression for the evidence canvas. Run against a local ChartAudit build."""

from argparse import ArgumentParser
import time

import requests
from playwright.sync_api import sync_playwright


HAS_VISIBLE_PDF = """
pageNumber => {
  const canvas = document.querySelector('[data-page-slot="' + pageNumber + '"] canvas');
  if (!canvas || canvas.width < 200 || !canvas.height) return false;
  const context = canvas.getContext('2d');
  const { data } = context.getImageData(0, 0, canvas.width, canvas.height);
  let ink = 0;
  for (let i = 0; i < data.length; i += 64) {
    if (data[i + 3] && Math.min(data[i], data[i + 1], data[i + 2]) < 205) ink++;
  }
  return ink / (data.length / 64) > 0.005;
}
"""


def ready_report(base, audit_id):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        response = requests.get(f"{base}/api/audits/{audit_id}", timeout=8)
        response.raise_for_status()
        report = response.json()
        if report["status"] == "failed":
            raise RuntimeError(report.get("error") or "The reference audit failed")
        if report["status"] not in {"queued", "running"}:
            return report
        time.sleep(1)
    raise TimeoutError("The reference audit did not finish")


def main():
    parser = ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8872")
    parser.add_argument("--audit-id", help="Reuse a completed original-paper report")
    args = parser.parse_args()
    if args.audit_id:
        audit_id = args.audit_id
    else:
        response = requests.post(f"{args.base}/api/demo?case=original", timeout=8)
        response.raise_for_status()
        audit_id = response.json()["id"]
    report = ready_report(args.base, audit_id)
    titles = {
        page: next(finding["title"] for finding in report["findings"]
                   if finding["pdf"] and finding["pdf"][0]["page"] == page)
        for page in (4, 6)
    }
    with sync_playwright() as runner, runner.chromium.launch(channel="msedge", headless=True) as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.goto(f"{args.base}/#/audit/{audit_id}", timeout=10000)
        for number in (4, 6, 4, 6):
            page.get_by_text(titles[number], exact=True).first.click(timeout=10000)
            page.wait_for_function(HAS_VISIBLE_PDF, arg=number, timeout=10000)
            print(f"Page {number}: PDF pixels verified", flush=True)
        canvas = page.locator('[data-page-slot="6"] canvas').first
        before_zoom = canvas.evaluate("canvas => canvas.width")
        page.get_by_title("放大", exact=True).click()
        page.wait_for_function("""width => document.querySelector('[data-page-slot="6"] canvas')?.width > width""",
                               arg=before_zoom, timeout=10000)
        page.wait_for_function(HAS_VISIBLE_PDF, arg=6, timeout=10000)
        page.set_viewport_size({"width": 1120, "height": 940})
        page.wait_for_function(HAS_VISIBLE_PDF, arg=6, timeout=10000)
        page.reload()
        page.get_by_text(titles[4], exact=True).first.click(timeout=10000)
        page.wait_for_function(HAS_VISIBLE_PDF, arg=4, timeout=10000)
        print("Zoom, resize and reload: PDF pixels verified", flush=True)


if __name__ == "__main__":
    main()
