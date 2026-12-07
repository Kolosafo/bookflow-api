"""Public App Store metadata destinations using the repository's existing policies."""
from html import escape
from pathlib import Path

from django.http import HttpResponse, HttpResponseNotAllowed
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_safe
import markdown

POLICY_ROOT = Path(__file__).resolve().parent.parent
SUPPORT_EMAIL = "app.bookflow@yahoo.com"


def policy_document(kind):
    filenames = {"privacy": "privacy.md", "terms": "terms.md"}
    text = (POLICY_ROOT / filenames[kind]).read_text(encoding="utf-8")
    return text.replace("[insert your support email]", SUPPORT_EMAIL)


def policy_payload(kind):
    text = policy_document(kind)
    return {
        "title": "Privacy Policy" if kind == "privacy" else "Terms of Use",
        "content": text,
        "content_html": markdown.markdown(text, extensions=["extra"]),
    }


def page(title, body, status=200):
    # Body consists of trusted checked-in Markdown or fixed HTML below, never a
    # query-string value or submitted support message.
    document = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>""" + escape(title) + """ · BookFlow</title><style>
*{box-sizing:border-box}body{margin:0;background:#faf7f1;color:#27332d;font:16px/1.75 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:760px;margin:auto;padding:48px 24px 64px}.brand{font-size:12px;font-weight:700;letter-spacing:3px;color:#92501d;text-decoration:none}
h1{font-size:36px;line-height:1.2;letter-spacing:-1px;margin:30px 0 24px}h2{font-size:22px;margin-top:36px}h3{font-size:18px}a{color:#92501d;overflow-wrap:anywhere}
li{margin:6px 0}hr{border:0;border-top:1px solid #ddd7ca;margin:30px 0}footer{margin-top:48px;padding-top:24px;border-top:1px solid #ddd7ca}nav{display:flex;gap:22px;flex-wrap:wrap}p{margin:16px 0}
</style></head><body><main><a class="brand" href="/account/support/">BOOKFLOW</a>""" + body + """<footer><nav>
<a href="/account/privacy/">Privacy policy</a><a href="/account/terms/">Terms of use</a><a href="/account/support/">Support</a>
</nav></footer></main></body></html>"""
    response = HttpResponse(document, status=status, content_type="text/html; charset=utf-8")
    response["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    response["X-Content-Type-Options"] = "nosniff"
    response["Referrer-Policy"] = "no-referrer"
    response["Cache-Control"] = "public, max-age=3600" if status == 200 else "no-store"
    return response


def policy_page(kind):
    try:
        body = markdown.markdown(policy_document(kind), extensions=["extra"])
        return page("Privacy policy" if kind == "privacy" else "Terms of use", body)
    except (OSError, UnicodeError):
        return page("Document unavailable", "<h1>Document unavailable</h1><p>Please contact <a href=\"mailto:" + SUPPORT_EMAIL + "\">" + SUPPORT_EMAIL + "</a> for a copy.</p>", status=503)


@require_safe
def privacy_page(request):
    return policy_page("privacy")


@require_safe
def terms_page(request):
    return policy_page("terms")


@csrf_exempt
def support_page(request):
    if request.method == "POST":
        # Preserve the existing authenticated/mobile support submission endpoint.
        from .views import contact_support
        return contact_support(request)
    if request.method not in ("GET", "HEAD"):
        return HttpResponseNotAllowed(["GET", "HEAD", "POST"])
    return page("Support", """<h1>How can we help?</h1>
<p>For help with BookFlow, email <a href="mailto:app.bookflow@yahoo.com">app.bookflow@yahoo.com</a>.</p>
<h2>Request account and associated-data deletion</h2>
<p>You can delete your BookFlow account in the app: open Settings, then Account management, then Close account.</p>
<p>To request deletion without the app, email us from the email address registered to your BookFlow account. Use the subject <strong>BookFlow account and data deletion request</strong>, identify the registered email address, and ask us to delete your account and associated data. We may need to verify the request before processing it. Do not send your password.</p>
<p><a href="mailto:app.bookflow@yahoo.com?subject=BookFlow%20account%20and%20data%20deletion%20request">Request deletion of my BookFlow account and data</a></p>
<p>Account deletion removes your profile and account-linked notes, saved library and bookmarks, chat history, reading goals and completion history, reminders, and usage records from BookFlow.</p>
<h3>Records held separately</h3>
<p>Support messages and AI reports linked to your account are removed by account deletion, including when they use a different contact email. We do not save new free-text deletion feedback.</p>
<p>Older or anonymous reports without an account link require a separately verified request. Include any request to remove these records in your email; we need to verify ownership separately before removing unlinked records. Support messages, AI reports, historical optional deletion feedback, and copies in BookFlow-controlled support mailboxes follow a 90-day retention policy. Messages delivered to your own mailbox remain under your control. Undated historical support records begin their 90-day period when the retention process is introduced.</p>
<p>We retain a minimal follow-up task with your account reference, registered email and owned support case references so BookFlow support can manually request RevenueCat customer deletion and remove associated support-email copies. Pending tasks remain until fulfilled; completed tasks are retained for 90 days after completion. Provider and mailbox cleanup is not automatic.</p>
<p>Database backups follow a 30-day retention period; deleted data may remain until a backup expires. Recorded deletions must be reapplied before restored data is used. Store or payment-provider billing records are held separately and may have their own necessary retention requirements.</p>
<h2>Apple subscriptions</h2><p>Deleting your BookFlow account does not cancel Apple billing. You can <a href="https://apps.apple.com/account/subscriptions/">manage or cancel your Apple subscription</a> in App Store settings.</p>
<h2>Google Play subscriptions</h2><p>Deleting your BookFlow account does not cancel Google Play billing. You can <a href="https://play.google.com/store/account/subscriptions">manage or cancel your Google Play subscription</a> in Google Play settings.</p>""")
