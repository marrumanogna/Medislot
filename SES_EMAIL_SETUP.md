# MediSlot HTML email deployment

1. In Amazon SES in the Lambda AWS region, verify the sender email identity. Set GitHub secret `SES_SENDER_EMAIL` to that address (defaults to `NOTIFY_PATIENT_EMAIL` if omitted).
2. In SES sandbox, verify both existing destination addresses (`NOTIFY_PATIENT_EMAIL`, `NOTIFY_DOCTOR_EMAIL`) or obtain production access. If only a doctor destination is configured, explicitly set the sender.
3. Run the existing deployment workflow, including auth-stack update and notifications Lambda artifact. CloudFormation removes the two managed SNS email subscriptions; manually remove any additional email subscriptions to avoid duplicate plain-text emails. SNS topics remain for machine consumers.
4. Test all event types in a nonproduction environment. SES destinations are the existing configured role-level addresses, NOT individual patient/doctor addresses. Do not use shared test destinations for real patient data.

SES and SNS have separate conditional dispatch keys so SES retries do not normally republish SNS. As with the original SNS design, a crash between an external send and recording success cannot guarantee exactly-once delivery. Existing event enrichment is unchanged. Missing values remain Not available. Live AWS delivery is not verified.
