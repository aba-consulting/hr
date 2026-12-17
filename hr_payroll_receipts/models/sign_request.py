import base64
import io
import logging
import re

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

PAYROLL_MONTHS = {
    1: 'ENERO', 2: 'FEBRERO', 3: 'MARZO', 4: 'ABRIL', 5: 'MAYO', 6: 'JUNIO',
    7: 'JULIO', 8: 'AGOSTO', 9: 'SEPTIEMBRE', 10: 'OCTUBRE', 11: 'NOVIEMBRE', 12: 'DICIEMBRE',
}
PAYROLL_PERIOD_RE = re.compile(r'PERIODO ABONADO.{0,200}?\b(0[1-9]|1[0-2])/(20\d\d)\b', re.S | re.I)


class SignRequest(models.Model):
    _inherit = 'sign.request'

    signer_partner_id = fields.Many2one(
        'res.partner',
        string='Signer',
        compute='_compute_signer_partner_id',
        store=True,
        help='Primary signer for grouping purposes',
    )

    @api.depends('request_item_ids.partner_id')
    def _compute_signer_partner_id(self):
        for request in self:
            request.signer_partner_id = request.request_item_ids[:1].partner_id if request.request_item_ids else False

    def _get_signed_pdf_data(self):
        """Return the signed PDF binary from this completed sign request."""
        self.ensure_one()
        # Odoo 19: completed_document_attachment_ids is a Many2many of ir.attachment
        att = self.sudo().completed_document_attachment_ids[:1]
        if att:
            return att.datas
        return False

    @api.model
    def _payroll_period_tag_name(self, text):
        """Return the tag name (e.g. 'NOVIEMBRE 2026') for the period in a receipt text, or False."""
        match = PAYROLL_PERIOD_RE.search(text or '')
        if not match:
            return False
        return f"{PAYROLL_MONTHS[int(match.group(1))]} {match.group(2)}"

    def _get_receipt_text(self):
        """Return the text of the receipt PDF(s) of the template (available before completion)."""
        self.ensure_one()
        try:
            from pypdf import PdfReader
        except ImportError:
            return ''
        texts = []
        for sign_doc in self.sudo().template_id.document_ids:
            data = sign_doc.attachment_id.datas
            if not data:
                continue
            reader = PdfReader(io.BytesIO(base64.b64decode(data)))
            texts.extend(page.extract_text() or '' for page in reader.pages)
        return '\n'.join(texts)

    def _add_payroll_period_tag(self):
        """Add the receipt period tag (uppercase 'MES AAAA'), keeping any existing tag.

        Returns the tag name added, or False when no period was found.
        """
        self.ensure_one()
        tag_name = self._payroll_period_tag_name(self._get_receipt_text())
        if not tag_name:
            _logger.info("Sign request %s: no payroll period found, no tag added", self.id)
            return False
        Tag = self.env['sign.template.tag'].sudo()
        tag = Tag.search([('name', '=ilike', tag_name)], limit=1) or Tag.create({'name': tag_name})
        if tag not in self.sudo().template_tags:
            self.sudo().write({'template_tags': [(4, tag.id)]})
        return tag_name

    def write(self, vals):
        res = super().write(vals)
        if vals.get('state') != 'signed':
            return res

        # 0. Tag with the receipt period; never block the signature
        for sign_req in self:
            try:
                with self.env.cr.savepoint():
                    sign_req._add_payroll_period_tag()
            except Exception:
                _logger.exception("Could not add payroll period tag to sign request %s", sign_req.id)

        # 1. Batch employer signatures
        batches = self.env['hr.payroll.receipt.batch'].sudo().search([
            ('sign_request_id', 'in', self.ids),
            ('state', '=', 'signing'),
        ])
        for batch in batches:
            batch.action_refresh_sign()

        # 2. Employee receipt signatures (with receipt line)
        lines = self.env['hr.payroll.receipt.line'].sudo().search([
            ('employee_sign_request_id', 'in', self.ids),
            ('state', '=', 'sent_to_sign'),
        ])
        for line in lines:
            signed_data = line.employee_sign_request_id._get_signed_pdf_data()
            signed_filename = (
                f"recibo_{line.batch_id.name}_{line.employee_id.name}_firmado.pdf"
            )
            line_vals = {'state': 'employee_signed'}

            if signed_data:
                line_vals['signed_pdf'] = signed_data
                line_vals['signed_pdf_filename'] = signed_filename

            line.write(line_vals)

        # 3. Delete original document from reference_doc after signing
        # Use postcommit to avoid interfering with _sign() which uses reference_doc after write()
        doc_ids_to_delete = []
        for sign_req in self.sudo():
            try:
                ref = sign_req.reference_doc
                if ref and hasattr(ref, '_name') and ref._name == 'documents.document' and ref.id:
                    doc_ids_to_delete.append(ref.id)
            except Exception as e:
                _logger.warning("Could not resolve reference_doc for sign request %s: %s", sign_req.id, e)

        if doc_ids_to_delete:
            dbname = self.env.cr.dbname
            ids_copy = list(doc_ids_to_delete)

            def _delete_docs_after_commit():
                try:
                    from odoo.modules.registry import Registry
                    from odoo import SUPERUSER_ID
                    with Registry(dbname).cursor() as cr:
                        env = api.Environment(cr, SUPERUSER_ID, {})
                        docs = env['documents.document'].browse(ids_copy).exists()
                        for doc in docs:
                            _logger.info(
                                "Deleting original document %s from Documents after signing completed",
                                doc.id,
                            )
                        docs.unlink()
                except Exception as e:
                    _logger.warning("postcommit: could not delete documents %s: %s", ids_copy, e)

            self.env.cr.postcommit.add(_delete_docs_after_commit)

        return res

    def action_merge_signed_pdfs(self):
        """Merge signed PDFs from selected sign requests into a single PDF for download.

        Uses the same approach as Odoo's native sign controller _handle_completed_download:
        calls _generate_completed_documents() if needed, then reads completed_document_ids[n].file.
        """
        try:
            from pypdf import PdfWriter, PdfReader
        except ImportError:
            raise UserError(_("Falta la librería pypdf. Instalala con: pip install pypdf"))

        signed_requests = self.filtered(lambda r: r.state == 'signed')
        if not signed_requests:
            raise UserError(_("No hay documentos firmados en la selección."))

        writer = PdfWriter()
        merged_count = 0
        errors = []

        for req in signed_requests.sudo():
            # Identical to Odoo's _handle_completed_download logic
            if not req.completed_document_ids:
                req._generate_completed_documents()

            if not req.completed_document_ids:
                errors.append(f"#{req.id} ({req.reference}): sin documento completado")
                continue

            for cdoc in req.completed_document_ids:
                if not cdoc.file:
                    continue
                try:
                    reader = PdfReader(io.BytesIO(base64.b64decode(cdoc.file)))
                    for page in reader.pages:
                        writer.add_page(page)
                    merged_count += 1
                except Exception as e:
                    errors.append(f"#{req.id} ({req.reference}): {e}")
                    _logger.exception("Could not merge PDF for sign.request %s", req.id)

        if merged_count == 0:
            detail = '\n'.join(errors) if errors else _("Ningún documento tiene PDF completado.")
            raise UserError(_("No se pudo generar el PDF combinado:\n%s", detail))

        buf = io.BytesIO()
        writer.write(buf)
        merged_b64 = base64.b64encode(buf.getvalue()).decode()

        attachment = self.env['ir.attachment'].sudo().create({
            'name': 'recibos_firmados.pdf',
            'datas': merged_b64,
            'mimetype': 'application/pdf',
            'res_model': 'sign.request',
            'res_id': self.ids[0],
        })

        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{attachment.id}?download=true',
            'target': 'new',
        }
