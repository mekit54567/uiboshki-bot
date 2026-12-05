# iOS Simulator QA pilot

Manual workflow: Actions → iOS Simulator QA pilot → Run workflow (once the workflow is on the default branch). The initial draft PR triggers one restricted validation run for this branch before merge.

The job boots a fresh GitHub-hosted iPhone simulator and runs a Flutter integration harness using the production LoginScreen and a synthetic in-memory API response. It captures the login screen and the review-code input after a real tap. It is not a full app journey, native device verification, production login, end-to-end network test, visual comparison, or AI evaluation. No OpenAI key, real user data, store credentials, upload or deployment are involved.

The workflow artifact includes logs and two screenshots. A green run means the scripted assertions and artifact existence passed, not that screenshots were visually inspected or the UI is acceptable. Inspect the screenshots independently before calling the pilot accepted. Simulator conditions do not replace a physical iPhone test.
