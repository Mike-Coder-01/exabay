from django import forms
from django import forms
from control_panel.models import SellerPayoutResolution

class SellerRejectionForm(forms.Form):
    reason = forms.CharField(
        widget=forms.Textarea(attrs={
            "class": "auth-field__input",
            "rows": 4,
            "placeholder": "Explain what the seller needs to fix before verification.",
        }),
        min_length=10,
    )


class ContactUserForm(forms.Form):
    subject = forms.CharField(
        max_length=255,
        widget=forms.TextInput(attrs={
            "class": "auth-field__input",
            "placeholder": "Subject",
        }),
    )
    message = forms.CharField(
        widget=forms.Textarea(attrs={
            "class": "auth-field__input",
            "rows": 4,
            "placeholder": "Write a clear follow-up message.",
        }),
        min_length=5,
    )



from django import forms

from control_panel.models import SellerPayoutInvestigation


class SellerPayoutInvestigationForm(forms.ModelForm):

    class Meta:
        model = SellerPayoutInvestigation

        fields = [
            "reason",
            "provider_reference",
            "findings",
            "outcome",
        ]

        widgets = {
            "reason": forms.Textarea(attrs={
                "rows": 3,
                "placeholder": "Why is this payout being investigated?",
            }),
            "provider_reference": forms.TextInput(attrs={
                "placeholder": "AzamPay transaction reference (if available)",
            }),
            "findings": forms.Textarea(attrs={
                "rows": 5,
                "placeholder": "Record evidence received from AzamPay",
            }),
        }

    def clean(self):
        cleaned_data = super().clean()

        outcome = cleaned_data.get("outcome")
        findings = cleaned_data.get("findings", "").strip()
        reference = cleaned_data.get(
            "provider_reference", ""
        ).strip()

        if outcome in [
            SellerPayoutInvestigation.OUTCOME_CONFIRMED_PAID,
            SellerPayoutInvestigation.OUTCOME_CONFIRMED_FAILED,
        ]:
            if not findings:
                self.add_error(
                    "findings",
                    "Evidence is required for a confirmed outcome.",
                )

            if not reference:
                self.add_error(
                    "provider_reference",
                    "A provider reference is required for a confirmed outcome.",
                )

        return cleaned_data



class SellerPayoutResolutionRequestForm(forms.Form):

    investigation_id = forms.IntegerField(
        widget=forms.HiddenInput()
    )

    proposed_outcome = forms.ChoiceField(
        choices=SellerPayoutResolution.OUTCOME_CHOICES
    )

    provider_reference = forms.CharField(
        max_length=150,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "AzamPay reference or support case ID",
            }
        ),
    )

    evidence = forms.CharField(
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 5,
                "placeholder": "Describe the evidence received from AzamPay",
            }
        ),
    )


class SellerPayoutResolutionDecisionForm(forms.Form):

    decision = forms.ChoiceField(
        choices=[
            (
                SellerPayoutResolution.STATUS_APPROVED,
                "Approve resolution",
            ),
            (
                SellerPayoutResolution.STATUS_REJECTED,
                "Reject resolution",
            ),
        ],
        widget=forms.RadioSelect,
    )

    approval_notes = forms.CharField(
        min_length=10,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 5,
                "placeholder": (
                    "Explain your decision and the evidence reviewed."
                ),
            }
        ),
    )


class SellerPayoutFinalizationForm(forms.Form):
    verification_method = forms.CharField(
        max_length=100,
        help_text="Example: Verified AzamPay support ticket",
    )

    provider_reference = forms.CharField(max_length=150)

    verification_evidence = forms.CharField(
        min_length=20,
        widget=forms.Textarea(attrs={"rows": 5}),
        help_text="Record who confirmed the outcome, when, and how.",
    )

    provider_confirmed = forms.BooleanField(
        required=True,
        label=(
            "I independently verified the final transaction "
            "outcome with AzamPay."
        ),
    )


class SellerPayoutResendRequestForm(forms.Form):
    reason = forms.CharField(
        min_length=10,
        widget=forms.Textarea(attrs={
            "rows": 3,
            "placeholder": "Explain why this failed payout needs a resend.",
        }),
    )


class SellerPayoutResendDecisionForm(forms.Form):
    decision = forms.ChoiceField(
        choices=[
            ("approve", "Approve resend"),
            ("reject", "Reject resend"),
        ],
    )

    approval_notes = forms.CharField(
        min_length=10,
        widget=forms.Textarea(attrs={
            "rows": 3,
            "placeholder": "Explain the decision and evidence reviewed.",
        }),
    )


from orders.models import FulfillmentDispute


class FulfillmentDisputeDecisionForm(forms.Form):

    decision = forms.ChoiceField(
        choices=FulfillmentDispute.RESOLUTION_CHOICES,
        widget=forms.RadioSelect,
        label="Decision",
    )

    resolution_notes = forms.CharField(
        min_length=10,
        max_length=5000,
        widget=forms.Textarea(attrs={
            "class": "form-control",
            "rows": 5,
            "placeholder": (
                "Explain the evidence reviewed and why "
                "you made this decision."
            ),
        }),
        label="Decision notes",
        help_text="A decision note of at least 10 characters is required.",
    )

from orders.models import BuyerRefund


class BuyerRefundForm(forms.Form):
    phone_number = forms.CharField(
        max_length=20,
        label="Buyer mobile-money number",
        widget=forms.TextInput(attrs={
            "class": "form-control",
            "placeholder": "e.g. 0712345678",
        }),
    )

    network = forms.ChoiceField(
        choices=BuyerRefund.NETWORK_CHOICES,
        label="Mobile-money network",
        widget=forms.Select(attrs={
            "class": "form-control",
        }),
    )

    approved_amount = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=1,
        label="Approved refund amount (TZS)",
        widget=forms.NumberInput(attrs={
            "class": "form-control",
            "min": "1",
            "step": "1",
        }),
    )

    def clean_phone_number(self):
        phone = self.cleaned_data["phone_number"].strip()
        digits = "".join(char for char in phone if char.isdigit())

        if len(digits) not in (9, 10, 12):
            raise forms.ValidationError(
                "Enter a valid Tanzanian mobile-money number."
            )

        if len(digits) == 12 and not digits.startswith("255"):
            raise forms.ValidationError("Invalid phone number.")

        if len(digits) == 10 and not digits.startswith("0"):
            raise forms.ValidationError("Use a number starting with 0.")

        if len(digits) == 9 and not digits.startswith("7"):
            raise forms.ValidationError("Invalid Tanzanian mobile number.")

        return digits

    def clean_approved_amount(self):
        amount = self.cleaned_data["approved_amount"]

        if amount != amount.to_integral_value():
            raise forms.ValidationError(
                "Refund amount must be a whole TZS amount."
            )

        return amount