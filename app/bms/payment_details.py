"""How a payment came in, beyond its method (office, 2026-12-05): the bank, account number and check number of a check,
the reference of a GCash payment or bank transfer, the date written on a check, and the cashier's remarks. The office
reconciles checks with the bank by these, so a check cannot be saved without its bank, account number and number.

`clean` is pure: the route reads the form, this decides what is kept and what is missing."""
from dataclasses import dataclass, fields

from . import UserError, ui

MAX_TEXT = 60
MAX_REMARKS = ui.REASON_MAX  # the remarks box of the cashier form

# method -> the details it needs, in the order the form asks for them. A method missing here is refused (fail closed).
REQUIRED = {
    'cash': (),
    'check': ('bank', 'bank_account_no', 'reference_no'),
    'bank': ('bank', 'reference_no'),
    'gcash': ('reference_no',),
    'other': (),
}
# method -> the details it keeps; anything else typed (a bank left over after switching to cash) is dropped.
KEPT = {**REQUIRED, 'check': ('bank', 'bank_account_no', 'reference_no', 'check_date', 'check_amount_cents')}
# method -> the details a report shows for its payments (remarks for every method).
SHOWN = {method: (*(name for name in kept if name != 'check_amount_cents'), 'remarks') for method, kept in KEPT.items()}
REFERENCE_LABELS = {'check': 'Check number', 'bank': 'Transfer reference number', 'gcash': 'GCash reference number'}
LABELS = {'bank': 'Bank', 'bank_account_no': 'Account number', 'check_date': 'Date on the check', 'remarks': 'Remarks',
          'check_amount_cents': 'Amount of the check'}


@dataclass(frozen=True)
class Details:
    bank: str = ''
    bank_account_no: str = ''
    reference_no: str = ''
    check_date: str = ''
    remarks: str = ''
    check_amount_cents: int = 0   # the amount written on a check; one check may pay several receipts

    def as_row(self):
        return {item.name: getattr(self, item.name) for item in fields(self)}


NONE = Details()
COLUMNS = tuple(item.name for item in fields(Details))   # the payments columns that hold them


SHORT_LABELS = {'bank': 'Bank', 'bank_account_no': 'Account no.', 'check_date': 'Check date', 'remarks': 'Remarks'}


def label(method, name):
    return REFERENCE_LABELS.get(method, 'Reference number') if name == 'reference_no' else LABELS[name]


def short_label(method, name):
    """The column heading of a report table, where width is short."""
    if name == 'reference_no':
        return 'Check no.' if method == 'check' else 'Reference no.'
    return SHORT_LABELS[name]


def clean(method, *, bank='', bank_account_no='', reference_no='', check_date='', remarks='', check_amount_cents=0):
    """Details of one payment: the ones its method needs must be there, the ones it does not use are dropped.

    `check_date` comes already checked as a date ('' when not typed), `check_amount_cents` already parsed (0 when not
    typed). Raises UserError naming the first missing detail."""
    if method not in REQUIRED:
        raise UserError('That payment method is not known. Reload the page and try again.')
    typed = {'bank': bank, 'bank_account_no': bank_account_no, 'reference_no': reference_no, 'check_date': check_date}
    typed = {name: ' '.join(str(value or '').split()) for name, value in typed.items()}
    for name in REQUIRED[method]:
        if not typed[name]:
            raise UserError(f'Type the {label(method, name).lower()} of the {_method_words(method)}.')
    for name, value in typed.items():
        if len(value) > MAX_TEXT:
            raise UserError(f'The {label(method, name).lower()} is too long (at most {MAX_TEXT} characters).')
    remarks = ' '.join(str(remarks or '').split())
    if len(remarks) > MAX_REMARKS:
        raise UserError(f'The remarks are too long (at most {MAX_REMARKS} characters).')
    if check_amount_cents < 0:
        raise UserError('The amount of the check cannot be below zero.')
    kept = {name: typed[name] for name in KEPT[method] if name != 'check_amount_cents'}
    if 'check_amount_cents' in KEPT[method]:
        kept['check_amount_cents'] = check_amount_cents
    return Details(**kept, remarks=remarks)


def check_key(bank_account_no, reference_no):
    """What makes two payments the same check: the account number and the check number, compared without spaces, dashes
    or letter case. The bank name is left out on purpose: it is typed freely ("BDO", "BDO Llano")."""
    def plain(text):
        return ''.join(ch for ch in str(text or '').upper() if ch.isalnum())
    return plain(bank_account_no), plain(reference_no)


def _method_words(method):
    return {'check': 'check', 'bank': 'bank transfer', 'gcash': 'GCash payment'}.get(method, 'payment')
