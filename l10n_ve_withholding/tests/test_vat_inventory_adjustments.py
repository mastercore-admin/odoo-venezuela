# -*- coding: utf-8 -*-
##############################################################################
# Author: Mastercore Sinapsys Global®
# Copyright: 2026-Present.
# License OPL-1 (Odoo Proprietary License v1.0)
# See https://www.odoo.com/documentation/master/legal/licenses.html
##############################################################################
from types import SimpleNamespace
from unittest.mock import patch

from odoo import Command
from odoo.tests import TransactionCase, tagged
from odoo.addons.account_withholding_automatic.models.account_tax import (
    AccountTax as AutomaticAccountTax,
)

from ..models.account_payment_group import AccountPaymentGroup


class OriginLines(list):
    """Only the selected payable lines are needed by these calculations."""

    @property
    def _origin(self):
        return self


@tagged('post_install', '-at_install')
class TestVatInventoryAdjustments(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.vat = cls.env['account.tax'].create({
            'name': 'IVA (16.0%) compras',
            'amount_type': 'percent',
            'amount': 16.0,
            'type_tax_use': 'purchase',
        })
        cls.withholding = cls.env['account.tax'].new({
            'name': 'Retención de IVA en compras',
            'amount_type': 'fixed',
            'withholding_type': 'partner_tax',
            'withholding_amount_type': 'untaxed_amount',
        })
        cls.partner = cls.env['res.partner'].new({
            'name': 'Proveedor de prueba',
            'vat_retention': '75',
        })

    def _make_invoice(self, move_type='in_invoice', rate=16.0, tax_adjustments=False):
        self.vat.amount = rate
        refund = move_type == 'in_refund'
        repartitions = (
            self.vat.refund_repartition_line_ids if refund
            else self.vat.invoice_repartition_line_ids
        )
        repartition = repartitions.filtered(
            lambda line: line.repartition_type == 'tax'
        )[:1]
        tax_amount = self.env.company.currency_id.round(177543.10 * rate / 100)
        tax_values = {
            'name': self.vat.name,
            'display_type': 'tax',
            'tax_repartition_line_id': repartition.id,
            'tax_base_amount': 177543.10,
            'debit': 0 if refund else tax_amount,
            'credit': tax_amount if refund else 0,
            'amount_currency': -tax_amount if refund else tax_amount,
        }
        lines = [Command.create(tax_values)]
        if tax_adjustments:
            for adjustment in (2081.49, -2081.49):
                balance = -adjustment if refund else adjustment
                values = dict(tax_values, **{
                    'tax_base_amount': 13009.31 if adjustment > 0 else -13009.31,
                    'debit': max(balance, 0),
                    'credit': max(-balance, 0),
                    'amount_currency': balance,
                })
                lines.append(Command.create(values))
        for debit, credit in ((2081.49, 0), (0, 2081.49)):
            lines.append(Command.create({
                'name': self.vat.name,
                'display_type': 'cogs',
                'debit': debit,
                'credit': credit,
                'amount_currency': debit - credit,
            }))
        return self.env['account.move'].new({
            'move_type': move_type,
            'currency_id': self.env.company.currency_id.id,
            'line_ids': lines,
        })

    def _calculate(self, invoice):
        payable = SimpleNamespace(
            move_id=invoice,
            currency_id=invoice.currency_id,
            balance=-205950.0,
        )
        group = SimpleNamespace(
            to_pay_move_line_ids=OriginLines([payable]),
            company_id=self.env.company,
            commercial_partner_id=self.partner,
            iva=True,
        )
        AccountPaymentGroup._compute_selected_debt_taxed([group])
        # Isolate the inherited preliminary calculation; exercise the actual
        # VAT selection, payment amounts and certificate distribution together.
        with patch.object(AutomaticAccountTax, 'get_withholding_vals', return_value={}):
            vals = self.withholding.get_withholding_vals(group)
        return group, vals, vals['withholding_distribution_ids'][1][2]

    def _assert_invoice_amounts(self, invoice, expected_tax, expected_withholding):
        group, vals, distribution = self._calculate(invoice)
        currency = self.env.company.currency_id
        self.assertEqual(currency.round(group.selected_debt_taxed), expected_tax)
        self.assertEqual(currency.round(vals['withholdable_invoiced_amount']), 177543.10)
        for field in ('amount', 'amount_company_currency', 'period_withholding_amount'):
            self.assertEqual(currency.round(vals[field]), expected_withholding)
        self.assertEqual(currency.round(distribution['invoice_amount']), 177543.10)
        self.assertEqual(currency.round(distribution['tax_amount']), expected_tax)
        self.assertEqual(currency.round(distribution['withholding_amount']), expected_withholding)

    def test_supplier_invoice_b697981(self):
        self._assert_invoice_amounts(
            self._make_invoice(tax_adjustments=True), 28406.90, 21305.18,
        )

    def test_refund_with_offsetting_tax_adjustments(self):
        self._assert_invoice_amounts(
            self._make_invoice('in_refund', tax_adjustments=True),
            28406.90, 21305.18,
        )

    def test_supplier_refund(self):
        self._assert_invoice_amounts(
            self._make_invoice('in_refund'), 28406.90, 21305.18,
        )

    def test_tax_label_does_not_determine_vat(self):
        invoice = self._make_invoice()
        tax_line = invoice.line_ids.filtered(lambda line: line.display_type == 'tax')
        tax_line.name = 'IVA de proveedor con etiqueta personalizada'
        self._assert_invoice_amounts(invoice, 28406.90, 21305.18)

    def test_cogs_with_tax_reference_is_excluded(self):
        invoice = self._make_invoice()
        tax_line = invoice.line_ids.filtered(lambda line: line.display_type == 'tax')
        cogs = invoice.line_ids.filtered(lambda line: line.display_type == 'cogs')
        cogs.tax_repartition_line_id = tax_line.tax_repartition_line_id
        self._assert_invoice_amounts(invoice, 28406.90, 21305.18)

    def test_other_supported_vat_rates(self):
        for rate in (8.0, 15.0, 31.0):
            with self.subTest(rate=rate):
                invoice = self._make_invoice(rate=rate)
                currency = self.env.company.currency_id
                tax_amount = currency.round(177543.10 * rate / 100)
                self._assert_invoice_amounts(
                    invoice, tax_amount, currency.round(tax_amount * 0.75),
                )
