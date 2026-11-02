##############################################################################
# For copyright and license notices, see __manifest__.py file in module root
# directory
##############################################################################
from re import search
from datetime import datetime, timedelta
from odoo import models, fields, api, _
from odoo.exceptions import UserError
import json
# import time
import logging

_logger = logging.getLogger(__name__)

class AccountVatLedgerXlsx(models.AbstractModel):
    _name = 'report.l10n_ve_vat_ledger.account_vat_ledger_xlsx'
    _inherit = 'report.report_xlsx.abstract'
    _description = "Xlsx Account VAT Ledger"



    def find_values(self, id, json_repr):
        results = []

        def _decode_dict(a_dict):
            try:
                results.append(a_dict[id])
            except KeyError:
                pass
            return a_dict
        # Return value ignored.
        json.loads(json_repr, object_hook=_decode_dict)
        return results

    def _get_vat_book_document_kind(self, move):
        if move.move_type in ("in_refund", "out_refund") and not move.debit_origin_id:
            return "credit_note"
        if move.debit_origin_id:
            return "debit_note"
        return "invoice"

    def _round_book_amount(self, amount):
        rounded = round(amount or 0.0, 2)
        return 0.0 if abs(rounded) < 0.005 else rounded

    def _get_sale_invoice_ledger_date(self, invoice):
        invoice_date = invoice.l10n_ve_invoice_date or invoice.invoice_date
        if isinstance(invoice_date, datetime):
            return invoice_date.date()
        return invoice_date

    def _get_move_vat_breakdown(self, move):
        """Return signed VAT buckets from posted tax lines.

        The VAT books must reflect the accounting move as posted. Using tax lines
        avoids recomputing taxes from invoice lines with a potentially different
        exchange rate or rounding path.
        """
        document_kind = self._get_vat_book_document_kind(move)
        sign = -1 if document_kind == "credit_note" else 1
        buckets = {
            16.0: {"base": 0.0, "tax": 0.0, "label": "16%"},
            8.0: {"base": 0.0, "tax": 0.0, "label": "8%"},
            15.0: {"base": 0.0, "tax": 0.0, "label": "15%"},
        }

        for tax_line in move.line_ids.filtered(lambda line: line.tax_line_id):
            rate = round(abs(float(tax_line.tax_line_id.amount or 0.0)), 2)
            if rate not in buckets:
                continue
            buckets[rate]["base"] += abs(tax_line.tax_base_amount or 0.0) * sign
            buckets[rate]["tax"] += abs(tax_line.balance or 0.0) * sign

        untaxed_total = abs(move.amount_untaxed_signed or 0.0) * sign
        taxable_base_total = sum(values["base"] for values in buckets.values())
        base_exempt = untaxed_total - taxable_base_total

        base_16 = self._round_book_amount(buckets[16.0]["base"])
        iva_16 = self._round_book_amount(buckets[16.0]["tax"])
        base_8 = self._round_book_amount(buckets[8.0]["base"])
        iva_8 = self._round_book_amount(buckets[8.0]["tax"])
        base_15 = self._round_book_amount(buckets[15.0]["base"])
        iva_15 = self._round_book_amount(buckets[15.0]["tax"])
        base_exempt = self._round_book_amount(base_exempt)

        return {
            "document_kind": document_kind,
            "sign": sign,
            "untaxed_total": self._round_book_amount(untaxed_total),
            "base_exempt": base_exempt,
            "base_16": base_16,
            "iva_16": iva_16,
            "alic_16": "16%" if base_16 else "",
            "base_8": base_8,
            "iva_8": iva_8,
            "alic_8": "8%" if base_8 else "",
            "base_15": base_15,
            "iva_15": iva_15,
            "alic_15": "15%" if base_15 else "",
        }

    def get_amount_base_amount(self, line, tax=False):
        # Convertir usando la API de currency para evitar búsquedas N+1 en res.currency.rate
        base_imponible = 0
        tax_amount = 0
        total = 0
        company_currency = line.move_id.company_currency_id
        if line.currency_id != company_currency:
            try:
                base_imponible = line.currency_id._convert(
                    line.price_subtotal,
                    company_currency,
                    line.move_id.company_id,
                    line.move_id.l10n_ve_invoice_date,
                )
            except Exception:
                # Fallback: usar el subtotal sin conversión
                base_imponible = line.price_subtotal
        else:
            base_imponible = line.price_subtotal
        tax_amount = round((base_imponible * (tax / 100)), 2) if tax else 0
        total = tax_amount + base_imponible
        return {
            'base_imponible': round(base_imponible, 2),
            'tax_amount': tax_amount,
            'total': total,
        }

    def _get_purchase_withholding_signed_amount(self, withholding):
        """Return withholding amount with sign for purchase VAT ledger.

        Business rule: if withholding is associated to a credit note,
        amount must be negative.
        """
        amount = abs(withholding.amount or 0.0)

        # Preferred source: withholding distribution lines (most reliable in runtime).
        try:
            withholding_data = withholding._get_withholding_lines()
        except Exception:
            withholding_data = {}
        if isinstance(withholding_data, dict):
            detail_lines = withholding_data.get("lines", [])
        elif isinstance(withholding_data, list):
            detail_lines = withholding_data
        else:
            detail_lines = []
        if any(line.get("move_type") in ("in_refund", "out_refund") for line in detail_lines):
            return -amount

        related_moves = self.env["account.move"]

        if "reconciled_invoice_ids" in withholding._fields:
            related_moves |= withholding.reconciled_invoice_ids
        if "invoice_ids" in withholding.payment_id._fields:
            related_moves |= withholding.payment_id.invoice_ids
        if "l10n_ve_move_line_taxes_ids" in withholding._fields:
            related_moves |= withholding.l10n_ve_move_line_taxes_ids.mapped("move_id")

        related_moves = related_moves.filtered(
            lambda move: move.move_type in ("in_invoice", "in_refund", "out_invoice", "out_refund")
        )
        if any(move.move_type in ("in_refund", "out_refund") for move in related_moves):
            return -amount
        return amount

    def _get_withholding_related_moves(self, withholding):
        """Return related invoices/credit notes linked to a withholding.

        Priority:
        1) VAT tax move lines linked to the withholding (`l10n_ve_move_line_taxes_ids`)
        2) Explicit M2M link invoice<->withholding (`account.move.l10n_ve_withholding_ids`)
        3) Payment invoices as compatibility fallback.
        """
        related_moves = self.env["account.move"]

        # Primary relation in l10n_ve_withholding for VAT flows.
        if "l10n_ve_move_line_taxes_ids" in withholding._fields:
            related_moves |= withholding.l10n_ve_move_line_taxes_ids.mapped("move_id")

        # Explicit linkage persisted when posting payments with withholdings.
        related_moves |= self.env["account.move"].search(
            [("l10n_ve_withholding_ids", "in", withholding.id)]
        )

        # Backward compatibility with older data models.
        if "reconciled_invoice_ids" in withholding._fields:
            related_moves |= withholding.reconciled_invoice_ids
        if "invoice_ids" in withholding.payment_id._fields:
            related_moves |= withholding.payment_id.invoice_ids

        return related_moves.filtered(
            lambda move: move.move_type in ("in_invoice", "in_refund", "out_invoice", "out_refund")
        )

    def _get_withholding_docs_text(self, withholding, preferred_field="name"):
        """Return a safe string for affected documents in reports."""
        moves = self._get_withholding_related_moves(withholding)
        if not moves:
            return ""

        values = [value for value in moves.mapped(preferred_field) if value]
        if not values:
            fallback_field = "ref" if preferred_field == "name" else "name"
            values = [value for value in moves.mapped(fallback_field) if value]
        if not values:
            return ""
        # Keep insertion order while removing duplicates.
        return ", ".join(dict.fromkeys(values))

    def _get_sale_withholding_signed_amount(self, withholding):
        """Return withholding amount with sign for sales VAT ledger.

        Business rule: if withholding is associated to a credit note,
        amount must be negative.
        """
        amount = (
            withholding.amount
            if withholding.currency_id.id == withholding.company_id.currency_id.id
            else withholding.amount_company_currency
        )
        amount = abs(amount or 0.0)

        # Preferred source: withholding distribution lines (most reliable in runtime).
        try:
            withholding_data = withholding._get_withholding_lines()
        except Exception:
            withholding_data = {}
        if isinstance(withholding_data, dict):
            detail_lines = withholding_data.get("lines", [])
        elif isinstance(withholding_data, list):
            detail_lines = withholding_data
        else:
            detail_lines = []
        if any(line.get("move_type") in ("in_refund", "out_refund") for line in detail_lines):
            return -amount

        related_moves = self.env["account.move"]

        if "reconciled_invoice_ids" in withholding._fields:
            related_moves |= withholding.reconciled_invoice_ids
        if "invoice_ids" in withholding.payment_id._fields:
            related_moves |= withholding.payment_id.invoice_ids
        if "l10n_ve_move_line_taxes_ids" in withholding._fields:
            related_moves |= withholding.l10n_ve_move_line_taxes_ids.mapped("move_id")

        related_moves = related_moves.filtered(
            lambda move: move.move_type in ("in_invoice", "in_refund", "out_invoice", "out_refund")
        )
        if any(move.move_type in ("in_refund", "out_refund") for move in related_moves):
            return -amount
        return amount

    def _get_report_withholdings(self, ledger):
        """Exclude canceled withholdings, including stale stored relations."""
        return ledger.withholding_ids.filtered(
            lambda withholding: withholding.state != 'cancel'
        )

    def _is_import_purchase_move(self, move):
        return move.l10n_ve_purchase_type == 'import'

    def _get_purchase_book_columns(self):
        return [
            ('operation', 'Nro Oper.'),
            ('date', 'Fecha de la Factura o Documento'),
            ('document_type', 'Tipo de Documento'),
            ('document', 'Número de Documento'),
            ('control', 'Número de Control'),
            ('voucher', 'Número de Comprobante'),
            ('affected_document', 'Número Factura Afectada'),
            ('partner', 'Nombre o Razón Social'),
            ('vat', 'RIF'),
            ('total', 'Total Compras Bs. Incluyendo IVA.'),
            ('internal_exempt', 'Compras sin Derecho a Crédito I.V.A.'),
            ('import_exempt', 'Compras Exentas o Exoneradas (No Gravadas)'),
            ('import_base', 'Base Imponible'),
            ('import_rate', '% Alic.'),
            ('import_tax', 'Imp. I.V.A.'),
            ('base_16', 'Base Imponible'),
            ('alic_16', 'Alícuota 16%'),
            ('iva_16', 'Imp. I.V.A.'),
            ('base_8', 'Base Imponible'),
            ('alic_8', 'Alícuota 8%'),
            ('iva_8', 'Imp. I.V.A.'),
            ('base_15', 'Base Imponible'),
            ('alic_15', 'Alícuota 15%'),
            ('iva_15', 'Imp. I.V.A.'),
            ('withheld', 'I.V.A. Retenido por el comprador'),
        ]

    def _get_purchase_book_lines(self, ledger):
        unclassified = ledger.invoice_ids.filtered(
            lambda move: not move.l10n_ve_purchase_type
        )
        if unclassified:
            raise UserError(_(
                'Clasifique como Nacional o Importación las siguientes compras '
                'antes de imprimir el libro: %s',
                ', '.join('%s (ID %s)' % (move.display_name, move.id)
                          for move in unclassified[:10]),
            ))
        missing_forms = ledger.invoice_ids.filtered(
            lambda move: self._is_import_purchase_move(move)
            and not (move.l10n_ve_importation_form_number or '').strip()
        )
        if missing_forms:
            raise UserError(_(
                'Registre el número de planilla aduanera de las siguientes '
                'importaciones antes de imprimir el libro: %s',
                ', '.join('%s (ID %s)' % (move.display_name, move.id)
                          for move in missing_forms[:10]),
            ))

        lines = []
        labels = {
            'invoice': 'Factura',
            'credit_note': 'Nota de Crédito',
            'debit_note': 'Nota de Débito',
        }
        for move in ledger.invoice_ids:
            breakdown = self._get_move_vat_breakdown(move)
            is_import = self._is_import_purchase_move(move)
            origin = move.debit_origin_id or move.reversed_entry_id
            partner = move.partner_id
            values = {
                'date': move.invoice_date or move.date,
                'document_type': labels[breakdown['document_kind']],
                'document': (move.l10n_ve_importation_form_number or '').strip()
                if is_import else (move.ref or ''),
                'control': move.l10n_ve_control_number or '',
                'affected_document': origin.ref or '' if origin else '',
                'partner': 'Importación' if is_import else (partner.name or ''),
                'vat': '%s-%s' % (
                    partner.l10n_latam_identification_type_id.l10n_ve_code or '',
                    partner.vat or '',
                ),
                'total': -move.amount_total_signed,
                'internal_exempt': 0.0 if is_import else breakdown['base_exempt'],
                'import_exempt': breakdown['base_exempt'] if is_import else 0.0,
                'import_base': 0.0,
                'import_rate': '',
                'import_tax': 0.0,
                'withheld': 0.0,
            }
            rates = []
            for rate in (16, 8, 15):
                base_key, tax_key, rate_key = (
                    'base_%s' % rate, 'iva_%s' % rate, 'alic_%s' % rate
                )
                values[base_key] = 0.0 if is_import else breakdown[base_key]
                values[tax_key] = 0.0 if is_import else breakdown[tax_key]
                values[rate_key] = '' if is_import else breakdown[rate_key]
                if is_import:
                    values['import_base'] += breakdown[base_key]
                    values['import_tax'] += breakdown[tax_key]
                    if breakdown[base_key] or breakdown[tax_key]:
                        rates.append('%s%%' % rate)
            values['import_rate'] = rates[0] if len(rates) == 1 else ('Varias' if rates else '')
            lines.append({
                'values': values, 'id': move.id, 'kind': 'invoice',
                'is_import': is_import, 'breakdown': breakdown,
            })

        for retention in self._get_report_withholdings(ledger):
            partner = retention.partner_id
            lines.append({
                'values': {
                    'date': retention.date or retention.payment_id.date,
                    'document_type': 'Retención',
                    'voucher': retention.name or '',
                    'partner': partner.name or '',
                    'vat': '%s-%s' % (
                        partner.l10n_latam_identification_type_id.l10n_ve_code or '',
                        partner.vat or '',
                    ),
                    'withheld': self._get_purchase_withholding_signed_amount(retention),
                },
                'id': retention.id, 'kind': 'withholding',
            })
        return sorted(lines, key=lambda line: (
            line['values']['date'], line['kind'], line['id'],
        ))

    def _generate_purchase_xlsx_report(self, workbook, ledger):
        columns = self._get_purchase_book_columns()
        positions = {key: index for index, (key, label) in enumerate(columns)}
        lines = self._get_purchase_book_lines(ledger)
        sheet = workbook.add_worksheet(ledger.name[:31])
        header = workbook.add_format({
            'bold': True, 'border': 1, 'align': 'center', 'valign': 'vcenter',
            'fg_color': '#a64d79', 'font_color': 'white', 'text_wrap': True,
        })
        title = workbook.add_format({'bold': True, 'border': 1})
        text = workbook.add_format({'border': 1, 'align': 'center'})
        number = workbook.add_format({
            'border': 1, 'align': 'center', 'num_format': '#,##0.00',
        })
        date = workbook.add_format({
            'border': 1, 'align': 'center', 'num_format': 'dd-mm-yyyy',
        })
        total_format = workbook.add_format({
            'border': 1, 'bold': True, 'fg_color': '#f0f0f0',
            'num_format': '#,##0.00',
        })
        numeric_keys = {
            'total', 'internal_exempt', 'import_exempt', 'import_base',
            'import_tax', 'base_16', 'iva_16', 'base_8', 'iva_8',
            'base_15', 'iva_15', 'withheld',
        }
        for key, column in positions.items():
            width = 9 if key == 'operation' else 20
            if key == 'partner':
                width = 38
            elif key in numeric_keys:
                width = 24
            sheet.set_column(column, column, width)
        company = ledger.company_id
        sheet.merge_range('A1:D1', company.name, title)
        sheet.merge_range('A2:D2', '%s-%s' % (
            company.l10n_latam_identification_type_id.l10n_ve_code or '',
            company.vat or '',
        ), title)
        sheet.merge_range('A3:G3', ', '.join(filter(None, (
            company.street, company.city, company.state_id.name,
        ))), title)
        sheet.merge_range('A4:D4', ledger.name, title)
        sheet.merge_range(3, positions['import_exempt'], 3,
                          positions['import_tax'], 'Importaciones', header)
        sheet.merge_range(3, positions['base_16'], 3,
                          positions['iva_15'], 'Compras Internas', header)
        sheet.set_row(4, 65)
        for column, (key, label) in enumerate(columns):
            sheet.write(4, column, label, header)

        totals = dict.fromkeys(numeric_keys, 0.0)
        for row, entry in enumerate(lines, start=5):
            values = entry['values']
            values['operation'] = row - 4
            for column, (key, label) in enumerate(columns):
                value = values.get(key, '')
                style = date if key == 'date' else (number if key in numeric_keys else text)
                sheet.write(row, column, value, style)
                if key in numeric_keys and isinstance(value, (int, float)):
                    totals[key] += value

        total_row = 5 + len(lines)
        for column, (key, label) in enumerate(columns):
            value = 'TOTAL' if key == 'partner' else totals.get(key, '')
            sheet.write(total_row, column, value, total_format)
        self._write_purchase_book_summary(
            sheet, total_row + 5, positions, lines, totals,
            header, title, number, total_format,
        )

    def _write_purchase_book_summary(
        self, sheet, row, positions, lines, totals, header, title, number, total_format
    ):
        label_column = positions['partner']
        base_column = positions['import_exempt']
        tax_column = base_column + 1
        withheld_column = base_column + 2
        third_party_column = base_column + 3
        sheet.merge_range(row, label_column, row, base_column - 1,
                          'RESUMEN GENERAL', header)
        for column, label in (
            (base_column, 'Base Imponible'),
            (tax_column, 'Crédito fiscal'),
            (withheld_column, 'IVA retenido por el comprador'),
            (third_party_column, 'IVA retenido a terceros'),
        ):
            sheet.write(row, column, label, header)

        # Separate document kinds here; detail totals already include NC/ND once.
        amounts = {}
        for entry in lines:
            if entry['kind'] != 'invoice':
                continue
            scope = 'import' if entry['is_import'] else entry['breakdown']['document_kind']
            breakdown = entry['breakdown']
            for rate in ('exempt', 16, 8, 15):
                base_key = 'base_exempt' if rate == 'exempt' else 'base_%s' % rate
                tax = 0.0 if rate == 'exempt' else breakdown['iva_%s' % rate]
                key = (scope, rate)
                base_total, tax_total = amounts.get(key, (0.0, 0.0))
                amounts[key] = (base_total + breakdown[base_key], tax_total + tax)

        summary = [
            ('Total Compras Internas NO Gravadas', amounts.get(('invoice', 'exempt'), (0, 0))),
            ('Total Notas de Crédito NO Gravadas', amounts.get(('credit_note', 'exempt'), (0, 0))),
            ('Total Notas de Débito NO Gravadas', amounts.get(('debit_note', 'exempt'), (0, 0))),
            ('Total Importaciones Exentas o Exoneradas', amounts.get(('import', 'exempt'), (0, 0))),
            ('Total Compras de Importación Gravadas', tuple(
                sum(amounts.get(('import', rate), (0, 0))[index] for rate in (16, 8, 15))
                for index in (0, 1)
            )),
        ]
        for kind, label in (
            ('invoice', 'Total Compras Internas'),
            ('credit_note', 'Total Notas de Crédito aplicadas en Compras'),
            ('debit_note', 'Total Notas de Débito aplicadas en Compras'),
        ):
            for rate in (16, 8, 15):
                summary.append(('%s %s%%' % (label, rate), amounts.get((kind, rate), (0, 0))))

        base_total = sum(totals[key] for key in (
            'internal_exempt', 'import_exempt', 'import_base', 'base_16', 'base_8', 'base_15',
        ))
        tax_total = sum(totals[key] for key in ('import_tax', 'iva_16', 'iva_8', 'iva_15'))
        summary.append(('Total', (base_total, tax_total)))
        for offset, (label, (base, tax)) in enumerate(summary, start=1):
            last_row = offset == len(summary)
            style = total_format if last_row else number
            sheet.merge_range(row + offset, label_column, row + offset,
                              base_column - 1, label, total_format if last_row else title)
            sheet.write(row + offset, base_column, self._round_book_amount(base), style)
            sheet.write(row + offset, tax_column, self._round_book_amount(tax), style)
            sheet.write(row + offset, withheld_column, totals['withheld'] if last_row else 0, style)
            sheet.write(row + offset, third_party_column, 0, style)

    def generate_xlsx_report(self, workbook, data, account_vat):
        for obj in account_vat:
            if obj.type == 'purchase':
                self._generate_purchase_xlsx_report(workbook, obj)
                continue
            report_name = obj.name
            sheet = workbook.add_worksheet(report_name[:31])
            title = workbook.add_format({'bold': True})
            bold = workbook.add_format({'bold': True, 'border':1})


            # Resumen IVA
            # sheet2 = workbook.add_worksheet('Resumen consolidado de IVA')

            # style nuevo
            cell_format = workbook.add_format({
                'bold': 1,
                'border': 1,
                'align': 'center',
                'valign': 'vcenter',
                'fg_color': '#a64d79',
                'font_color': 'white',
                'text_wrap': 1})

            cell_format_1 = workbook.add_format({
                'bold': 1,
                'border': 1,
                'align': 'center',
                'fg_color': '#a64d79',
                'font_color': 'white'})

            cell_format_2 = workbook.add_format({
                'bold': 1,
                'border': 1,
                'align': 'left',
                'fg_color': '#a64d79',
                'font_color': 'white'})

            title = workbook.add_format({
                'bold': 1,
                'border': 1,
                'align': 'center',
                'valign': 'vcenter'})

            title_style = workbook.add_format({
                'bold': 1,
                'border': 1,
                'align': 'left'})

            line = workbook.add_format({
                'border': 1,
                'align': 'center'})

            line_number = workbook.add_format({
                'border': 1,
                'num_format': '#,##0.00',
                'align': 'center'})
            
            line_total = workbook.add_format({
                'border': 1,
                'fg_color': '#f0f0f0',
                'num_format': '#,##0.00',
                'bold': 1,
                'align': 'center'})

            date_line = workbook.add_format(
                {'border': 1, 'num_format': 'dd-mm-yyyy',
                 'align': 'center'})
            
            date_time_line = workbook.add_format(
                {'border': 1, 'num_format': 'dd-mm-yyyy hh:mm',
                 'align': 'center'})

            sheet.set_column(0, 0, 9)
            sheet.set_column(1, 4, 20)
            sheet.set_column(5, 10, 13)
            sheet.set_column(11, 14, 24)

            # Establece el ancho de la columna A en 30
            sheet.set_column(5, 5, 30)
            sheet.set_column(5, 6, 30)
            sheet.set_column(5, 7, 30)
            sheet.set_column(5, 8, 30)
            sheet.set_column(5, 9, 30)
            sheet.set_column(5, 11, 30)
            sheet.set_column(5, 12, 30)
            sheet.set_column(5, 13, 30)
            sheet.set_column(5, 14, 30)
            sheet.set_column(5, 15, 30)
            sheet.set_column(5, 16, 30)
            sheet.set_column(5, 17, 30)
            sheet.set_column(5, 18, 30)
            sheet.set_column(5, 19, 30)
            sheet.set_column(5, 20, 30)
            sheet.set_column(5, 21, 30)
            sheet.set_column(5, 22, 30)
            sheet.set_column(5, 23, 30)
            sheet.set_column(5, 24, 30)
            sheet.set_column(5, 25, 30)
            sheet.set_column(5, 26, 30)
            sheet.set_column(5, 27, 30)
            sheet.set_column(5, 28, 30)
            sheet.set_column(5, 29, 30)
            sheet.set_column(5, 30, 30)
            sheet.set_column(5, 31, 31)
            sheet.set_column(5, 32, 32)
            sheet.set_column(5, 33, 33)
            sheet.set_column(5, 34, 34)
            sheet.set_column(5, 35, 35)
# _____________________________________________________________________________________
# _____________________________________________________________________________________
            if obj.type == 'sale':

                sheet.merge_range('A1:D1', obj.company_id.name, title_style)
                # sheet.merge_range('E2:S2', 'LIBRO DE VENTAS (FECHA DESDE:' + ' ' + str(obj.date_from) + ' ' + 'HASTA:' + ' ' + str(obj.date_from) + ')', title)
                sheet.merge_range('A2:D2', _('%s-%s', obj.company_id.l10n_latam_identification_type_id.l10n_ve_code, obj.company_id.vat), title_style)
                address = obj.company_id.street + ', ' + obj.company_id.city + ', ' + obj.company_id.state_id.name
                sheet.merge_range('A3:G3', _('%s', address), title_style)
                sheet.merge_range('A4:D4', obj.name,title_style)

                # alto de las celdas
                sheet.set_row(4, 30)

                sheet.write(4, 0, 'Nro Oper.', cell_format)
                sheet.write(4, 1, 'Fecha de la Factura', cell_format)
                sheet.write(4, 2, 'Tipo de Documento', cell_format)
                sheet.write(4, 3, 'Factura o Número de Documento', cell_format)
                sheet.write(4, 4, 'Número de Control', cell_format)
                sheet.write(4, 5, 'Número Factura Afectada', cell_format)
                sheet.write(4, 6, 'N° comprobante', cell_format)
                sheet.write(4, 7, 'Nombre o Razón Social', cell_format)
                sheet.write(4, 8, 'RIF', cell_format)
                sheet.write(4, 9, 'Total Ventas  Bs. Incluyendo IVA.', cell_format)

                # celda adicional Ventas por cuenta de terceros
                sheet.merge_range('K4:N4', 'Ventas por cuenta de terceros', cell_format)
                sheet.write(4, 10, 'Ventas Internas No Gravadas', cell_format)
                sheet.write(4, 11, 'Base Imponible', cell_format)
                sheet.write(4, 12, '% Alicuota.', cell_format)
                sheet.write(4, 13, 'Impuesto I.V.A', cell_format)

                # celda adicional Contribuyente
                sheet.merge_range('O4:X4', 'Contribuyente', cell_format)
                sheet.write(4, 14, 'Ventas Internas No Gravadas', cell_format)
                sheet.write(4, 15, 'Base Imponible', cell_format)
                sheet.write(4, 16, '% Alicuota General', cell_format)
                sheet.write(4, 17, 'Impuesto I.V.A', cell_format)
                sheet.write(4, 18, 'Base Imponible', cell_format)
                sheet.write(4, 19, '% Alicuota Reducida', cell_format)
                sheet.write(4, 20, 'Impuesto I.V.A', cell_format)
                sheet.write(4, 21, 'Base Imponible', cell_format)
                sheet.write(4, 22, '% Alicuota Adicional', cell_format)
                sheet.write(4, 23, 'Impuesto I.V.A', cell_format)

                # celda adicional No Contribuyente
                sheet.merge_range('Y4:AH4', 'No Contribuyente', cell_format)
                sheet.write(4, 24, 'Ventas Internas No Gravadas', cell_format)
                sheet.write(4, 25, 'Base Imponible', cell_format)
                sheet.write(4, 26, '% Alicuota.', cell_format)
                sheet.write(4, 27, 'Impuesto I.V.A', cell_format)
                sheet.write(4, 28, 'Base Imponible', cell_format)
                sheet.write(4, 29, '% Alicuota Reducida', cell_format)
                sheet.write(4, 30, 'Impuesto I.V.A', cell_format)
                sheet.write(4, 31, 'Base Imponible', cell_format)
                sheet.write(4, 32, '% Alicuota Adicional', cell_format)
                sheet.write(4, 33, 'Impuesto I.V.A', cell_format)

                # celda adicional Retención IVA
                sheet.write(4, 34, 'I.V.A Retenido', cell_format)
                sheet.write(4, 35, 'I.G.T.F Percibido', cell_format)

            row = 5
            total_base_exento = 0.00
            total_base_exento_credito = 0.00
            total_base_exento_debito = 0.00
            total_base_imponible_16 = 0.00
            total_iva_16 = 0.00
            total_iva_16_retenido = 0.00
            total_iva_16_igtf = 0.00

            total_base_imponible_8 = 0.00
            total_iva_8 = 0.00
            total_iva_8_igtf = 0.00

            total_base_imponible_15 = 0.00
            total_iva_15 = 0.00
            total_iva_15_igtf = 0.00
            alic = ''

            total_base_imponible_15 = 0.00
            total_iva_15 = 0.00

            total_nota_credito_16 = 0.00
            total_nota_credito_iva_16 = 0.00
            total_nota_credito_8 = 0.00
            total_nota_credito_iva_8 = 0.00
            total_nota_credito_15 = 0.00
            total_nota_credito_iva_15 = 0.00
            total_nota_debito_16 = 0.00
            total_nota_debito_iva_16 = 0.00
            total_nota_debito_8 = 0.00
            total_nota_debito_iva_8 = 0.00
            total_nota_debito_15 = 0.00
            total_nota_debito_iva_15 = 0.00

            """ 
                Totales columnas ventas
             """

            total_base_exento_contribuyente = 0.00
            total_base_imponible_contribuyente_16 = 0.00
            total_iva_contribuyente_16 = 0.00
            total_base_imponible_contribuyente_8 = 0.00
            total_iva_contribuyente_8 = 0.00
            total_base_imponible_contribuyente_15 = 0.00
            total_iva_contribuyente_15 = 0.00

            total_base_exento_no_contribuyente = 0.00
            total_base_imponible_no_contribuyente_16 = 0.00
            total_iva_no_contribuyente_16 = 0.00
            total_base_imponible_no_contribuyente_8 = 0.00
            total_iva_no_contribuyente_8 = 0.00
            total_base_imponible_no_contribuyente_15 = 0.00
            total_iva_no_contribuyente_15 = 0.00
            total_igtf = 0.00

            """ 
                Totales columnas compras
             """

            c_total_base_exento = 0.00
            c_total_base_imponible_16 = 0.00
            c_total_iva_16 = 0.00
            c_total_base_imponible_8 = 0.00
            c_total_iva_8 = 0.00
            c_total_base_imponible_15 = 0.00
            c_total_iva_15 = 0.00
            c_total_igtf = 0.00
          
            i = 0
            
            """ 
                Retenciones
             """
            tax_withholding_id = []
            retens = self._get_report_withholdings(obj)
            # Índice por fecha de retenciones (si no hay retenciones quedará vacío)
            retenciones_by_date = {}
            retenciones = []
            if retens:
                # Indexar retenciones por fecha para acceso O(1)
                for r in retens:
                    retenciones_by_date.setdefault(r.date, []).append(r)
                retenciones = list(retens)
            if obj.type == 'sale':
                invoices = [inv for inv in obj.invoice_ids if self._get_sale_invoice_ledger_date(inv)]
                invoices = sorted(invoices, key=lambda x: self._get_sale_invoice_ledger_date(x))
            
            date_reference = obj.date_from
            
            for idx, invoice in enumerate(invoices):
                if obj.type == 'sale':
                    # Asegurar que comparamos fechas con fechas (invoice puede tener datetime)
                    inv_date = self._get_sale_invoice_ledger_date(invoice)
                    if not inv_date:
                        continue  # Salta facturas sin fecha válida
                    if date_reference <= inv_date:
                        while date_reference < inv_date:
                            # usar índice por fecha cuando esté disponible
                            coincident_date = retenciones_by_date.get(date_reference, []) if 'retenciones_by_date' in locals() else [tup for tup in retenciones if date_reference == tup.date]
                            if coincident_date:
                                for reten in list(coincident_date):
                                    amount_reten = self._get_sale_withholding_signed_amount(reten)
                                    total_iva_16_retenido += amount_reten
                                    i += 1
                                    # contador de la factura
                                    sheet.write(row, 0, i, line)
                                    # codigo fecha
                                    sheet.write(row, 1, reten.date or 'FALSE', date_line)
                                    # tipo de documento
                                    sheet.write(row, 2, 'Retención', line)

                                    sheet.write(row, 3, '', line)
                                    sheet.write(row, 4, '', line)
                                    # Documento afectado
                                    sheet.write(row, 5, self._get_withholding_docs_text(reten, "name"), line)
                                    # Numero de comrpobante
                                    sheet.write(row, 6, reten.name, line)
                                    # nombre del partner
                                    sheet.write(row, 7, reten.partner_id.name or 'FALSE', line)
                                    # Rif del cliente
                                    sheet.write(row, 8, '%s-%s' % (reten.partner_id. \
                                        l10n_latam_identification_type_id.l10n_ve_code or 'FALSE',
                                        reten.partner_id.vat or 'FALSE'), line)
                                    sheet.write(row, 9, '', line)
                                    sheet.write(row, 10, '', line)
                                    sheet.write(row, 11, '', line)
                                    sheet.write(row, 12, '', line)
                                    sheet.write(row, 13, '', line)
                                    sheet.write(row, 14, '', line)
                                    sheet.write(row, 15, '', line)
                                    sheet.write(row, 16, '', line)
                                    sheet.write(row, 17, '', line)
                                    sheet.write(row, 18, '', line)
                                    sheet.write(row, 19, '', line)
                                    sheet.write(row, 20, '', line)
                                    sheet.write(row, 21, '', line)
                                    sheet.write(row, 22, '', line)
                                    sheet.write(row, 23, '', line)
                                    sheet.write(row, 24, '', line)
                                    sheet.write(row, 25, '', line)
                                    sheet.write(row, 26, '', line)
                                    sheet.write(row, 27, '', line)
                                    sheet.write(row, 34, amount_reten, line_number)
                                    sheet.write(row, 35, '', line)
                                    # mantener listas sincronizadas sin fallar si el elemento
                                    # ya fue eliminado por otra rama del flujo
                                    try:
                                        retenciones.remove(reten)
                                    except ValueError:
                                        pass
                                    try:
                                        retenciones_by_date[date_reference].remove(reten)
                                        if not retenciones_by_date[date_reference]:
                                            del retenciones_by_date[date_reference]
                                    except Exception:
                                        pass
                                    row +=1
                            # avanzar la fecha siempre para no reprocesar el mismo día
                            date_reference += timedelta(days=1)
                    
                    i += 1

                    # contador de la factura
                    sheet.write(row, 0, i, line)
                    # codigo fecha
                    sheet.write(row, 1, invoice.l10n_ve_invoice_date or invoice.invoice_date or 'FALSE', date_time_line)
                    # tipo de documento
                    
                    if invoice.move_type == 'out_invoice' and not invoice.debit_origin_id:
                        sheet.write(row, 2, 'Factura', line)
                    elif invoice.move_type == 'out_invoice' and invoice.debit_origin_id:
                        sheet.write(row, 2, 'Nota de Debito', line)
                    elif invoice.move_type == 'out_refund' and not invoice.debit_origin_id:
                        sheet.write(row, 2, 'Nota de Credito', line)
                    elif invoice.move_type == 'in_invoice':
                        sheet.write(row, 2, 'Factura', line)
                    elif invoice.move_type == 'in_refund' and not invoice.debit_origin_id:
                        sheet.write(row, 2, 'Nota de Credito', line)
                    elif invoice.move_type == 'in_refund' and invoice.debit_origin_id:
                        sheet.write(row, 2, 'Nota de Debito', line)

                    # Número de Documento
                    sheet.write(row, 3, invoice._get_name_vat_ledger() or 'FALSE', line)
                    # Número de Control
                    sheet.write(row, 4, invoice.l10n_ve_control_number or 'FALSE', line)

                    # Factura cancelada
                    if invoice.state == 'cancel':
                        sheet.write(row, 5, '', line)
                        sheet.write(row, 6, '', line)
                        sheet.write(row, 7, 'ANULADA', line)

                    
                    else:
                        # Número Factura Afectada si es de debito o credito
                        if invoice.move_type == 'out_refund':
                            if invoice.reversed_entry_id:
                                sheet.write(row, 5, invoice._get_reverse_name_vat_ledger(), line)
                            else:
                                sheet.write(row, 5, '', line)
                        elif invoice.debit_origin_id:
                            sheet.write(row, 5, invoice._get_debit_name_vat_ledger(), line)
                        else:
                            sheet.write(row, 5, '', line)
                        sheet.write(row, 6, '', line)
                        # nombre del partner
                        sheet.write(row, 7, invoice.partner_id.name or 'FALSE', line)
                        # Rif del cliente
                        sheet.write(row, 8, '%s-%s' % (invoice.partner_id. \
                            l10n_latam_identification_type_id.l10n_ve_code or 'FALSE',
                            invoice.partner_id.vat or 'FALSE'), line)

                        # Total Ventas Bs.Incluyendo IVA
                        if invoice.state != 'cancel':
                            sheet.write(row, 9, invoice.amount_total_signed, line_number)
                        else:
                            sheet.write(row, 9, '0', line)
                        
                        #Ventas por cuentas de tercero
                        sheet.write(row, 10, '', line)
                        sheet.write(row, 11, '', line)
                        sheet.write(row, 12, '', line)
                        sheet.write(row, 13, '', line)


                        # sheet.write(row, 9, invoice.amount_untaxed_signed, line)
                        # Impuesto IVA Bs.
                        # sheet.write(row, 10, invoice.amount_tax_signed, line)
                        # if invoice.amount_tax_signed == 0:
                        #     sheet.write(row, 8, 'Exento', line)
                        # else:
                        #     sheet.write(row, 8, '16', line)

                        
                        #############################

                        ####IMPUESTOS##########
                        
                        tax_breakdown = self._get_move_vat_breakdown(invoice)
                        document_kind = tax_breakdown['document_kind']
                        base_exento = tax_breakdown['base_exempt']
                        base_imponible = tax_breakdown['base_16']
                        iva_16 = tax_breakdown['iva_16']
                        alic_16 = tax_breakdown['alic_16']
                        base_imponible_8 = tax_breakdown['base_8']
                        iva_8 = tax_breakdown['iva_8']
                        alic_8 = tax_breakdown['alic_8']
                        base_imponible_15 = tax_breakdown['base_15']
                        iva_15 = tax_breakdown['iva_15']
                        alic_15 = tax_breakdown['alic_15']

                        if document_kind == 'invoice':
                            total_base_exento += base_exento
                            total_base_imponible_16 += base_imponible
                            total_iva_16 += iva_16
                            total_base_imponible_8 += base_imponible_8
                            total_iva_8 += iva_8
                            total_base_imponible_15 += base_imponible_15
                            total_iva_15 += iva_15
                        elif document_kind == 'credit_note':
                            total_base_exento_credito += base_exento
                            total_nota_credito_16 += base_imponible
                            total_nota_credito_iva_16 += iva_16
                            total_nota_credito_8 += base_imponible_8
                            total_nota_credito_iva_8 += iva_8
                            total_nota_credito_15 += base_imponible_15
                            total_nota_credito_iva_15 += iva_15
                        else:
                            total_base_exento_debito += base_exento
                            total_nota_debito_16 += base_imponible
                            total_nota_debito_iva_16 += iva_16
                            total_nota_debito_8 += base_imponible_8
                            total_nota_debito_iva_8 += iva_8
                            total_nota_debito_15 += base_imponible_15
                            total_nota_debito_iva_15 += iva_15
                        
                        #Contribuyentes
                        if invoice.partner_id.l10n_latam_identification_type_id.is_vat:
                            total_base_exento_contribuyente += base_exento if base_exento else 0.00
                            total_base_imponible_contribuyente_16 += base_imponible if base_imponible else 0.00
                            total_iva_contribuyente_16 += iva_16 if iva_16 else 0.00
                            total_base_imponible_contribuyente_8 += base_imponible_8 if base_imponible_8 else 0.00
                            total_iva_contribuyente_8 += iva_8 if iva_8 else 0.00
                            total_base_imponible_contribuyente_15 += base_imponible_15 if base_imponible_15 else 0.00
                            total_iva_contribuyente_15 += iva_15 if iva_15 else 0.00

                            sheet.write(row, 14, base_exento, line_number)
                            sheet.write(row, 15, base_imponible, line_number)
                            sheet.write(row, 16, alic_16, line_number)
                            sheet.write(row, 17, iva_16, line_number)
                            sheet.write(row, 18, base_imponible_8, line_number)
                            sheet.write(row, 19, alic_8, line_number)
                            sheet.write(row, 20, iva_8, line_number)
                            sheet.write(row, 21, base_imponible_15, line_number)
                            sheet.write(row, 22, alic_15, line_number)
                            sheet.write(row, 23, iva_15, line_number)

                            sheet.write(row, 24, '', line)
                            sheet.write(row, 25, '', line)
                            sheet.write(row, 26, '', line)
                            sheet.write(row, 27, '', line)
                            sheet.write(row, 28, '', line)
                            sheet.write(row, 29, '', line)
                            sheet.write(row, 30, '', line)
                            sheet.write(row, 31, '', line)
                            sheet.write(row, 32, '', line)
                            sheet.write(row, 33, '', line)

                        #No contribuyentes
                        else:

                            total_base_exento_no_contribuyente += base_exento if base_exento else 0.00
                            total_base_imponible_no_contribuyente_16 += base_imponible if base_imponible else 0.00
                            total_iva_no_contribuyente_16 += iva_16 if iva_16 else 0.00
                            total_base_imponible_no_contribuyente_8 += base_imponible_8 if base_imponible_8 else 0.00
                            total_iva_no_contribuyente_8 += iva_8 if iva_8 else 0.00
                            total_base_imponible_no_contribuyente_15 += base_imponible_15 if base_imponible_15 else 0.00
                            total_iva_no_contribuyente_15 += iva_15 if iva_15 else 0.00

                            sheet.write(row, 14, '', line)
                            sheet.write(row, 15, '', line)
                            sheet.write(row, 16, '', line)
                            sheet.write(row, 17, '', line)
                            sheet.write(row, 18, '', line)
                            sheet.write(row, 19, '', line)
                            sheet.write(row, 20, '', line)
                            sheet.write(row, 21, '', line)
                            sheet.write(row, 22, '', line)
                            sheet.write(row, 23, '', line)


                            sheet.write(row, 24, base_exento, line_number)
                            sheet.write(row, 25, base_imponible, line_number)
                            sheet.write(row, 26, alic_16, line_number)
                            sheet.write(row, 27, iva_16, line_number)
                            sheet.write(row, 28, base_imponible_8, line_number)
                            sheet.write(row, 29, alic_8, line_number)
                            sheet.write(row, 30, iva_8, line_number)
                            sheet.write(row, 31, base_imponible_15, line_number)
                            sheet.write(row, 32, alic_15, line_number)
                            sheet.write(row, 33, iva_15, line_number)
                            # sheet.write(row, 27, iva, line)
                    
                        
                         #IGTF
            
                        igtf_amount = 0
                        # if invoice.payment_group_ids:
                        #     payments = invoice.payment_group_ids.mapped('payment_ids')
                        #     if payments and 'is_igtf' in self.env['account.payment']._fields:
                        #         payments_with_igtf = payments.filtered(lambda x: x.is_igtf)
                        #         for pay in payments_with_igtf:
                        #             igtf_amount += pay.igtf_amount_signed
                        #total_igtf += igtf_amount
                        total_igtf += invoice._get_igtf_amount()
                        sheet.write(row, 34, '', line_number)
                        sheet.write(row, 35, invoice._get_igtf_amount() , line_number)
                row += 1

            if len(retenciones) >= 1 and obj.type == 'sale':
                for reten in sorted(retenciones, key=lambda x: x.payment_id.date):
                    amount_reten = self._get_sale_withholding_signed_amount(reten)
                    total_iva_16_retenido += amount_reten
                    i += 1
                    # contador de la factura
                    sheet.write(row, 0, i, line)
                    # codigo fecha
                    sheet.write(row, 1, reten.date or 'FALSE', date_line)
                    # tipo de documento
                    sheet.write(row, 2, 'Retención', line)

                    sheet.write(row, 3, '', line)
                    sheet.write(row, 4, '', line)
                    # Documento afectado
                    sheet.write(row, 5, self._get_withholding_docs_text(reten, "name"), line)
                    # Numero de comprobante
                    sheet.write(row, 6, reten.name, line)
                    # nombre del partner
                    sheet.write(row, 7, reten.payment_id.partner_id.name or 'FALSE', line)
                    # Rif del cliente
                    sheet.write(row, 8, '%s-%s' % (reten.payment_id.partner_id. \
                        l10n_latam_identification_type_id.l10n_ve_code or 'FALSE',
                        reten.payment_id.partner_id.vat or 'FALSE'), line)
                    sheet.write(row, 9, '', line)
                    sheet.write(row, 10, '', line)
                    sheet.write(row, 11, '', line)
                    sheet.write(row, 12, '', line)
                    sheet.write(row, 13, '', line)
                    sheet.write(row, 14, '', line)
                    sheet.write(row, 15, '', line)
                    sheet.write(row, 16, '', line)
                    sheet.write(row, 17, '', line)
                    sheet.write(row, 18, '', line)
                    sheet.write(row, 19, '', line)
                    sheet.write(row, 20, '', line)
                    sheet.write(row, 21, '', line)
                    sheet.write(row, 22, '', line)
                    sheet.write(row, 23, '', line)
                    sheet.write(row, 24, '', line)
                    sheet.write(row, 25, '', line)
                    sheet.write(row, 26, '', line)
                    sheet.write(row, 28, '', line)
                    sheet.write(row, 29, '', line)
                    sheet.write(row, 30, '', line)
                    sheet.write(row, 31, '', line)
                    sheet.write(row, 32, '', line)
                    sheet.write(row, 33, '', line)
                    sheet.write(row, 34, amount_reten, line_number)
                    sheet.write(row, 35, '', line)
                    retenciones.remove(reten)
                    row +=1

            if obj.type == 'sale':
                # Totales de "Ventas por cuenta de terceros" (K, L, N)
                # usando los acumulados de contribuyentes y no contribuyentes.
                sheet.write((row), 10, 0, line_total)
                sheet.write((row), 11, 0, line_total)
                sheet.write((row), 13, 0, line_total)

                sheet.write((row), 14, total_base_exento_contribuyente, line_total)
                sheet.write((row), 15, total_base_imponible_contribuyente_16, line_total)
                sheet.write((row), 17, total_iva_contribuyente_16, line_total)
                sheet.write((row), 18, total_base_imponible_contribuyente_8, line_total)
                sheet.write((row), 20, total_iva_contribuyente_8, line_total)
                sheet.write((row), 21, total_base_imponible_contribuyente_15, line_total)
                sheet.write((row), 23, total_iva_contribuyente_15, line_total)

                sheet.write((row), 24, total_base_exento_no_contribuyente, line_total)
                sheet.write((row), 25, total_base_imponible_no_contribuyente_16, line_total)
                sheet.write((row), 27, total_iva_no_contribuyente_16, line_total)
                sheet.write((row), 28, total_base_imponible_no_contribuyente_8, line_total)
                sheet.write((row), 30, total_iva_no_contribuyente_8, line_total)
                sheet.write((row), 31, total_base_imponible_no_contribuyente_15, line_total)
                sheet.write((row), 33, total_iva_no_contribuyente_15, line_total)
                sheet.write((row), 34, total_iva_16_retenido, line_total)
                sheet.write((row), 35, total_igtf, line_total)
                
                # RESUMEN DE LOS TOTALES VENTAS
                row +=5
                sheet.merge_range('J%s:M%s' % (str(row+1), str(row+1)), 'RESUMEN GENERAL', cell_format_2)
                sheet.write((row), 13, 'Base Imponible', cell_format_1)
                sheet.write((row), 14, 'Débito fiscal', cell_format_1)
                sheet.write((row), 15, 'IVA Retenido', cell_format_1)
                sheet.write((row), 16, 'IGTF percibido', cell_format_1)

                sheet.merge_range('J%s:M%s' % (str(row+2), str(row+2)),  'Total Ventas Internas No Gravadas', title_style)
                sheet.write((row+1), 13, round(total_base_exento_contribuyente + total_base_exento_no_contribuyente ,2), line_number)
                sheet.write((row+1), 14, 0, line_number)
                sheet.write((row+1), 15, 0, line_number)
                sheet.write((row+1), 16, '', line_number)
                sheet.merge_range('J%s:M%s' % (str(row+3), str(row+3)),  'Total Nota de Credito No Gravadas', title_style)
                sheet.write((row+2), 13, round(total_base_exento_credito,2), line_number)
                sheet.write((row+2), 14, 0, line_number)
                sheet.write((row+2), 15, 0, line_number)
                sheet.write((row+2), 16, '', line_number)
                sheet.merge_range('J%s:M%s' % (str(row+4), str(row+4)),  'Total Nota de Debito No Gravadas', title_style)
                sheet.write((row+3), 13, round(total_base_exento_debito,2), line_number)
                sheet.write((row+3), 14, 0, line_number)
                sheet.write((row+3), 15, 0, line_number)
                sheet.write((row+3), 16, '', line_number)
                sheet.merge_range('J%s:M%s' % (str(row+5), str(row+5)), 'Total Ventas de Exportación ', title_style)
                sheet.write((row+4), 13, 0, line_number)
                sheet.write((row+4), 14, 0, line_number)
                sheet.write((row+4), 15, 0, line_number)
                sheet.write((row+4), 16, '', line_number)
                sheet.merge_range('J%s:M%s' % (str(row+6), str(row+6)), 'Total Ventas Internas afectadas sólo alícuota general 16.00%', title_style)
                sheet.write((row+5), 13, round(total_base_imponible_contribuyente_16 + total_base_imponible_no_contribuyente_16 - total_nota_credito_16 - total_nota_debito_16,2), line_number)
                sheet.write((row+5), 14, total_iva_16, line_number)
                sheet.write((row+5), 15, total_iva_16_retenido, line_number)
                sheet.write((row+5), 16, '', line_number)
                sheet.merge_range('J%s:M%s' % (str(row+7), str(row+7)), 'Total Ventas Internas afectadas sólo alícuota reducida 8.00%', title_style)
                sheet.write((row+6), 13, round(total_base_imponible_contribuyente_8 + total_base_imponible_no_contribuyente_8 - total_nota_credito_8 - total_nota_debito_8,2), line_number)
                sheet.write((row+6), 14, total_iva_8, line_number)
                sheet.write((row+6), 15, 0, line_number)
                sheet.write((row+6), 16, '', line_number)
                sheet.merge_range('J%s:M%s' % (str(row+8), str(row+8)), 'Total Ventas Internas afectadas  más adicional 15.00%', title_style)
                sheet.write((row+7), 13, round(total_base_imponible_contribuyente_15 + total_base_imponible_no_contribuyente_15 - total_nota_credito_15 - total_nota_debito_15,2), line_number)
                sheet.write((row+7), 14, total_iva_15, line_number)
                sheet.write((row+7), 15, 0, line_number)
                sheet.write((row+7), 16, '', line_number)
                sheet.merge_range('J%s:M%s' % (str(row+9), str(row+9)), 'Total Notas de Crédito o Devoluciones aplicadas en Ventas 16%', title_style)
                sheet.write((row+8), 13, total_nota_credito_16,line_number)
                sheet.write((row+8), 14, total_nota_credito_iva_16,line_number)
                sheet.write((row+8), 15, '',line_number)
                sheet.write((row+8), 16, '',line_number)
                sheet.merge_range('J%s:M%s' % (str(row+10), str(row+10)), 'Total Notas de Crédito o Devoluciones aplicadas en Ventas 8%', title_style)
                sheet.write((row+9), 13, total_nota_credito_8,line_number)
                sheet.write((row+9), 14, total_nota_credito_iva_8,line_number)
                sheet.write((row+9), 15, '',line_number)
                sheet.write((row+9), 16, '',line_number)
                sheet.merge_range('J%s:M%s' % (str(row+11), str(row+11)), 'Total Notas de Crédito o Devoluciones aplicadas en Ventas 15%', title_style)
                sheet.write((row+10), 13, total_nota_credito_15,line_number)
                sheet.write((row+10), 14, total_nota_credito_iva_15,line_number)
                sheet.write((row+10), 15, '',line_number)
                sheet.write((row+10), 16, '',line_number)
                sheet.merge_range('J%s:M%s' % (str(row+12), str(row+12)), 'Total Notas de Débito o recargos aplicadas en Ventas 16%:', title_style)
                sheet.write((row+11), 13, total_nota_debito_16,line_number)
                sheet.write((row+11), 14, total_nota_debito_iva_16,line_number)
                sheet.write((row+11), 15, '',line_number)
                sheet.write((row+11), 16, '',line_number)
                sheet.merge_range('J%s:M%s' % (str(row+13), str(row+13)), 'Total Notas de Débito o recargos aplicadas en Ventas 8%:', title_style)
                sheet.write((row+12), 13, total_nota_debito_8,line_number)
                sheet.write((row+12), 14, total_nota_debito_iva_8,line_number)
                sheet.write((row+12), 15, '',line_number)
                sheet.write((row+12), 16, '',line_number)
                sheet.merge_range('J%s:M%s' % (str(row+14), str(row+14)), 'Total Notas de Débito o recargos aplicadas en Ventas 15%:', title_style)
                sheet.write((row+13), 13, total_nota_debito_15,line_number)
                sheet.write((row+13), 14, total_nota_debito_iva_15,line_number)
                sheet.write((row+13), 15, '',line_number)
                sheet.write((row+13), 16, '',line_number)
                sheet.merge_range('J%s:M%s' % (str(row+15), str(row+15)), 'Total:', title_style)
                sheet.write((row+14), 13, total_base_exento_contribuyente + total_base_exento_no_contribuyente + total_base_imponible_contribuyente_16 + total_base_imponible_no_contribuyente_16\
                        + total_base_imponible_contribuyente_8 + total_base_imponible_no_contribuyente_8 \
                        + total_base_imponible_contribuyente_15 + total_base_imponible_no_contribuyente_15
                              + total_base_exento_credito \
                                    + total_base_exento_debito,line_number)
                sheet.write((row+14), 14, (total_iva_16 + total_iva_8 + total_iva_15 + \
                    total_nota_credito_iva_16 + total_nota_credito_iva_8 + total_nota_credito_iva_15 + \
                        total_nota_debito_iva_16 + total_nota_debito_iva_8 + total_nota_debito_iva_15),line_number)
                sheet.write((row+14), 15, total_iva_16_retenido,line_number)
                sheet.write((row+14), 16, total_igtf,line_number)
