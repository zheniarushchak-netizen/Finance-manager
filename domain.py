"""Pure validation and normalization extracted from the legacy application.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from numbers import Number
from uuid import UUID

import pandas as pd

NEEDS_REVIEW = "Needs Review"
TRANSFER_CATEGORIES = {
    "Loan Given", "Loan Repayment", "Family", "Cash Out", "Cash Deposit",
    "Rental Deposit Refund",
}
ALIASES = {
    "transaction_date": ("transaction_date", "Data wykonania", "Data operacji"),
    "amount": ("amount", "Kwota"),
    "currency": ("currency", "Waluta"),
    "transaction_type": ("transaction_type", "Typ transakcji"),
    "recipient": ("recipient", "Nazwa odbiorcy"),
    "sender": ("sender", "Nazwa nadawcy"),
    "merchant_name": ("merchant_name", "Merchant Name"),
    "category": ("category", "Category", "Kategoria"),
    "transaction_group": ("transaction_group", "Transaction group"),
}

COLUMNS = (
    "source_hash",
    "source_row",
    *ALIASES,
    "status",
    "raw_data",
)


class DataError(ValueError):
    """Safe validation message, containing no bank details or credentials."""


def text_or_none(value):
    if value is None or pd.isna(value):
        return None
    return str(value).strip() or None


def pick(row, field):
    for name in ALIASES[field]:
        value = row.get(name)
        if text_or_none(value) is not None:
            return value
    return None


def is_unclassified(value):
    text = text_or_none(value)
    return text is None or text.casefold() == NEEDS_REVIEW.casefold()


def amount_string(value):
    """Keep decimal precision; PostgreSQL numeric accepts a JSON string."""
    if value is None or isinstance(value, bool):
        raise DataError("Amount is missing or invalid.")
    cleaned = str(value).strip().replace("\u00a0", "").replace(" ", "")
    if "," in cleaned and "." in cleaned:
        raise DataError("Ambiguous amount: use one decimal separator.")
    try:
        amount = Decimal(cleaned.replace(",", "."))
    except InvalidOperation:
        raise DataError("Amount is invalid.") from None
    if not amount.is_finite():
        raise DataError("Amount must be finite.")
    return format(amount, "f")


def date_string(value):
    if value is None or pd.isna(value) or isinstance(value, Number):
        raise DataError("Transaction date is missing or invalid.")
    try:
        if isinstance(value, (date, datetime)):
            parsed = pd.Timestamp(value)
        else:
            value = str(value).strip()
            parsed = (pd.Timestamp(value) if re.match(r"^\d{4}-\d{2}-\d{2}", value)
                      else pd.to_datetime(value, dayfirst=True, errors="raise"))
        if pd.isna(parsed):
            raise ValueError
        return parsed.date().isoformat()
    except (ValueError, TypeError, OverflowError):
        raise DataError("Transaction date is invalid.") from None


def transaction_group(category, amount):
    if is_unclassified(category):
        return NEEDS_REVIEW
    if category in TRANSFER_CATEGORIES:
        return "Transfer"
    if category == "Salary":
        return "Salary"
    return "Expense" if Decimal(amount_string(amount)) < 0 else "Income"


def calculate_file_hash(file_data):
    return hashlib.sha256(file_data).hexdigest()


def prepare_transactions(data, file_hash=None):
    """Whitelist SQL fields, validate every row BEFORE the first write.

    source_row must identify a row in the original parsed statement, before any
    classification/filtering. Never derive it from the filtered output position.
    """
    if isinstance(data, pd.DataFrame):
        if not data.columns.is_unique:
            raise DataError("Duplicate spreadsheet column names.")
        data = data.to_dict(orient="records")
    result, seen = [], set()
    for row in data:
        source_hash = file_hash or row.get("source_hash")
        if not isinstance(source_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", source_hash):
            raise DataError("Missing or invalid file hash.")
        source_row = row.get("source_row")
        if isinstance(source_row, bool) or source_row is None:
            raise DataError("Missing stable source_row.")
        try:
            integer_row = int(source_row)
            if Decimal(str(source_row)) != integer_row or integer_row < 0:
                raise ValueError
        except (ValueError, TypeError, InvalidOperation, OverflowError):
            raise DataError("Invalid source_row.") from None
        key = (source_hash, integer_row)
        if key in seen:
            raise DataError("Duplicate source_row in the import.")
        seen.add(key)
        category = text_or_none(pick(row, "category")) or NEEDS_REVIEW
        if is_unclassified(category):
            category = NEEDS_REVIEW
        amount = amount_string(pick(row, "amount"))
        currency = text_or_none(pick(row, "currency"))
        if not currency or not re.fullmatch(r"[A-Za-z]{3}", currency):
            raise DataError("Currency must be a three-letter code.")
        status = text_or_none(row.get("status"))
        if status not in (None, "auto", "pending", "approved"):
            raise DataError("Unknown review status.")
        status = "pending" if is_unclassified(category) else (status or "auto")
        record = {name: text_or_none(pick(row, name)) for name in ALIASES}
        record.update(
            source_hash=source_hash, source_row=integer_row,
            transaction_date=date_string(pick(row, "transaction_date")),
            amount=amount, currency=currency.upper(), category=category, status=status,
            transaction_group=(text_or_none(pick(row, "transaction_group"))
                               or transaction_group(category, amount)),
        )
        if is_unclassified(record["transaction_group"]) and not is_unclassified(category):
            record["transaction_group"] = transaction_group(category, amount)
            
        record["raw_data"] = row.get("raw_data")

        result.append(record)
    json.dumps(result, allow_nan=False)
    return result


def classify_statement(frame, classifier):
    """Protect spreadsheet categories from the existing classifier's defaults."""
    if not isinstance(frame, pd.DataFrame) or not frame.columns.is_unique:
        raise DataError("Expected a spreadsheet with unique column names.")
    original = frame.copy().reset_index(drop=True)
    # Own this identity column: do not trust an uploaded source_row column.
    original["source_row"] = range(len(original))
    classified, _ = classifier(original.copy())
    if not isinstance(classified, pd.DataFrame) or "source_row" not in classified:
        raise DataError("Classifier must preserve the source_row column.")
    if classified["source_row"].duplicated().any():
        raise DataError("Classifier duplicated source rows.")
    output = []
    for row in classified.to_dict(orient="records"):
        identity = row["source_row"]
        if isinstance(identity, bool) or not isinstance(identity, int) or not 0 <= identity < len(original):
            raise DataError("Classifier changed source row identities.")
        source = original.iloc[identity].to_dict()
        # Усі початкові поля виписки до змін класифікатора.
        row["raw_data"] = {
            str(column): None if pd.isna(value) else str(value)
            for column, value in frame.iloc[identity].items()
        }
        # Financial facts and their dates always come from the parsed source.
        for field in ("transaction_date", "amount", "currency", "transaction_type", "recipient", "sender"):
            row[field] = pick(source, field)
        category = pick(source, "category")
        if not is_unclassified(category):
            row["category"] = text_or_none(category)
            row["status"] = "approved"
            row["transaction_group"] = (
                text_or_none(pick(source, "transaction_group"))
                or transaction_group(row["category"], row["amount"])
            )
        output.append(row)
    return output


