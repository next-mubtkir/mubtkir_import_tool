# Copyright (c) 2024, Nextash and contributors
# For license information, please see license.txt

import os
import re
import time

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils.file_manager import get_file_path

from .daftra_parser import validate_stage_data
from .importers import (
	import_customers,
	import_invoices,
	import_items,
	import_suppliers,
	validate_invoice_naming_series,
)

MAX_LOG_ROWS = 5000
SOFT_TIME_BUDGET_SEC = 2400  # 40 minutes per batch to stay safely below 3600s RQ timeout


class MubtkirImportTool(Document):
	def validate(self):
		if self.import_mode == "Single DocType" and not self.reference_doctype:
			frappe.throw(_("Please select a Reference Doctype."))

	def on_update(self):
		# Ensure all files attached to this document are public
		private_files = frappe.get_all(
			"File",
			filters={
				"attached_to_doctype": self.doctype,
				"attached_to_name": self.name,
				"is_private": 1,
			},
			pluck="name",
		)
		for fname in private_files:
			fdoc = frappe.get_doc("File", fname)
			fdoc.is_private = 0
			fdoc.save(ignore_permissions=True)

	def _resolve_path(self, file_url: str | None) -> str | None:
		if not file_url:
			return None
		path = get_file_path(file_url)
		if not os.path.exists(path):
			frappe.throw(_("Attached file not found on disk: {0}").format(file_url))
		return path

	def _get_configured_stages(self) -> list[tuple[str, str, str | None, bool]]:
		"""Return list of (stage_name, main_file_path, child_file_path, force_return) in strict order."""
		stages: list[tuple[str, str, str | None, bool]] = []
		if self.import_mode == "Single DocType":
			main_path = self._resolve_path(self.main_file)
			if not main_path:
				frappe.throw(_("Please attach the Main File (or Daftra ZIP)."))
			child_path = self._resolve_path(self.child_file)
			stages.append((self.reference_doctype, main_path, child_path, bool(self.is_return_import)))
			return stages

		stage_map = [
			("Item", self.products_file, None, False),
			("Customer", self.customers_file, self.customers_contacts_file, False),
			("Supplier", self.suppliers_file, self.suppliers_contacts_file, False),
			("Purchase Invoice", self.purchase_invoices_file, self.purchase_items_file, False),
			("Purchase Return", self.purchase_returns_file, self.purchase_returns_items_file, True),
			("Sales Invoice", self.sales_invoices_file, self.sales_items_file, False),
			("Sales Return", self.sales_returns_file, self.sales_returns_items_file, True),
		]
		for stage, main_url, child_url, force_ret in stage_map:
			if main_url:
				stages.append((stage, self._resolve_path(main_url), self._resolve_path(child_url), force_ret))

		if not stages:
			frappe.throw(_("Please attach at least one Daftra file to validate or import."))
		return stages

	def _append_logs(self, logs: list[dict]):
		"""Group duplicate error patterns so each unique error appears once with its occurrence count."""
		grouped: dict[tuple[str, str, str], dict] = {}
		for entry in logs:
			msg = str(entry.get("message") or "")
			# Normalize numbers/invoice refs to group identical error types together
			pattern = re.sub(r"\d+(?:\.\d+)?", "#", msg)
			key = (str(entry.get("stage") or ""), str(entry.get("severity") or ""), pattern)
			if key not in grouped:
				grouped[key] = {"entry": dict(entry), "count": 1}
			else:
				grouped[key]["count"] += 1

		for item in grouped.values():
			if len(self.import_logs or []) >= MAX_LOG_ROWS:
				break
			row = item["entry"]
			if item["count"] > 1:
				row["message"] = _("{0} (Occurred {1} times)").format(row["message"], item["count"])
			self.append("import_logs", row)

	@frappe.whitelist()
	def validate_files(self):
		"""Dry-run validation of all attached Daftra files without writing target records."""
		if not self.has_permission("write"):
			frappe.throw(_("Not permitted to validate import files."), frappe.PermissionError)

		stages = self._get_configured_stages()
		self.status = "Validating"
		self.set("import_logs", [])

		total_all = 0
		valid_all = 0
		error_count = 0
		summary_lines: list[str] = []

		for stage, main_path, child_path, force_ret in stages:
			res = validate_stage_data(
				stage=stage,
				main_file_path=main_path,
				child_file_path=child_path,
				tax_mode=self.tax_mode or "Both (Auto-detect per row)",
				force_return=force_ret,
			)
			ns_errors = validate_invoice_naming_series(stage, main_path, child_path, force_return=force_ret)
			for ns_err in ns_errors:
				res["logs"].append({
					"stage": _(stage),
					"row_number": 0,
					"reference_no": "",
					"severity": "Error",
					"message": ns_err,
				})
			total_all += res["total_records"]
			valid_all += res["valid_records"]
			stage_errors = sum(1 for l in res["logs"] if l["severity"] == "Error")
			error_count += stage_errors
			summary_lines.append(
				_("{0}: {1}/{2} valid ({3} errors)").format(
					_(stage), res["valid_records"], res["total_records"], stage_errors
				)
			)
			self._append_logs(res["logs"])

		self.total_records = total_all
		self.valid_records = valid_all
		self.validation_summary = "\n".join(summary_lines)
		self.status = "Validation Failed" if error_count > 0 else "Validated"
		self.save()
		return {
			"status": self.status,
			"total_records": self.total_records,
			"valid_records": self.valid_records,
			"error_count": error_count,
			"summary": self.validation_summary,
		}

	@frappe.whitelist()
	def start_import(self):
		"""Enqueue the import job in the background long queue."""
		if not self.has_permission("write"):
			frappe.throw(_("Not permitted to start import."), frappe.PermissionError)
		if self.status == "Importing":
			frappe.throw(_("Import is already running in the background."))

		stages = self._get_configured_stages()
		stage_names = {s[0] for s in stages}
		if ({"Sales Invoice", "Sales Return"} & stage_names) and not self.sales_taxes_and_charges_template:
			frappe.throw(_("Please select a Sales Taxes and Charges Template before importing Sales Invoices."))
		if ({"Purchase Invoice", "Purchase Return"} & stage_names) and not self.purchase_taxes_and_charges:
			frappe.throw(_("Please select a Purchase Taxes and Charges Template before importing Purchase Invoices."))

		ns_errors: list[str] = []
		for stage, main_path, child_path, force_ret in stages:
			ns_errors.extend(validate_invoice_naming_series(stage, main_path, child_path, force_return=force_ret))
		if ns_errors:
			frappe.throw("<br>".join(ns_errors))

		self.status = "Importing"
		self.imported_records = 0
		self.skipped_records = 0
		self.failed_records = 0
		for f in (
			"items_result",
			"customers_result",
			"suppliers_result",
			"purchase_result",
			"purchase_returns_result",
			"sales_result",
			"sales_returns_result",
		):
			self.set(f, "")
		self.set("import_logs", [])
		self.save()
		frappe.cache().delete_value(f"mubtkir_import_stop_{self.name}")

		frappe.enqueue_doc(
			self.doctype,
			self.name,
			"run_import_job",
			queue="long",
			timeout=3600,
			enqueue_after_commit=True,
			job_id=f"mubtkir_import_{self.name}",
			deduplicate=True,
		)
		return {"status": "Importing", "message": _("Import job enqueued.")}

	@frappe.whitelist()
	def stop_import(self):
		"""Signal the running background import job to stop and reset status."""
		return force_stop_import(self.name)

	def on_trash(self):
		"""Stop any running background import job if the import document is deleted."""
		_signal_stop_job(self.name)

	def run_import_job(self, stage_idx: int = 0, row_idx: int = 0):
		"""Background worker method executing stages in strict dependency order with auto-batch chaining."""
		prev_lang = getattr(frappe.local, "lang", "en")
		user_lang = (
			frappe.db.get_value("User", self.modified_by, "language")
			or frappe.db.get_single_value("System Settings", "language")
			or prev_lang
		)
		if user_lang:
			frappe.local.lang = user_lang

		prev_in_import = getattr(frappe.flags, "in_import", False)
		prev_mute_emails = getattr(frappe.flags, "mute_emails", False)
		frappe.flags.in_import = True
		frappe.flags.mute_emails = True
		chained_next = False
		job_start = time.monotonic()

		stage_field_map = {
			"Item": "items_result",
			"Customer": "customers_result",
			"Supplier": "suppliers_result",
			"Purchase Invoice": "purchase_result",
			"Purchase Return": "purchase_returns_result",
			"Sales Invoice": "sales_result",
			"Sales Return": "sales_returns_result",
		}

		try:
			stages = self._get_configured_stages()

			is_continuation = stage_idx > 0 or row_idx > 0
			total_imported = int(self.imported_records or 0) if is_continuation else 0
			total_skipped = int(self.skipped_records or 0) if is_continuation else 0
			total_failed = int(self.failed_records or 0) if is_continuation else 0
			total_records = int(self.total_records or 0) if is_continuation else 0
			summary_lines: list[str] = (
				[l for l in (self.validation_summary or "").splitlines() if l.strip()]
				if is_continuation
				else []
			)
			stopped_early = False

			for cur_stage_idx in range(stage_idx, len(stages)):
				stage, main_path, child_path, force_ret = stages[cur_stage_idx]
				cur_row_idx = row_idx if cur_stage_idx == stage_idx else 0
				if frappe.cache().get_value(f"mubtkir_import_stop_{self.name}"):
					stopped_early = True
					break

				def publish_progress(current, total, st=stage):
					frappe.publish_realtime(
						"mubtkir_import_progress",
						{
							"docname": self.name,
							"stage": _(st),
							"current": current,
							"total": total,
						},
						user=self.modified_by,
					)

				def should_stop():
					if frappe.cache().get_value(f"mubtkir_import_stop_{self.name}"):
						return True
					status = frappe.db.get_value(self.doctype, self.name, "status")
					return status is None or status == "Stopped on Stage Error"

				def time_budget_reached():
					return (time.monotonic() - job_start) >= SOFT_TIME_BUDGET_SEC

				if stage == "Item":
					res = import_items(
						main_path,
						child_path,
						skip_existing=bool(self.skip_existing),
						item_group=self.default_item_group,
						progress_cb=publish_progress,
						should_stop_cb=should_stop,
					)
				elif stage == "Customer":
					res = import_customers(
						main_path,
						child_path,
						skip_existing=bool(self.skip_existing),
						customer_group=self.default_customer_group,
						progress_cb=publish_progress,
						should_stop_cb=should_stop,
					)
				elif stage == "Supplier":
					res = import_suppliers(
						main_path,
						child_path,
						skip_existing=bool(self.skip_existing),
						supplier_group=self.default_supplier_group,
						progress_cb=publish_progress,
						should_stop_cb=should_stop,
					)
				elif stage in ("Purchase Invoice", "Purchase Return"):
					res = import_invoices(
						stage=stage,
						main_file_path=main_path,
						child_file_path=child_path,
						company=self.company,
						tax_mode=self.tax_mode or "Both (Auto-detect per row)",
						tax_template=self.purchase_taxes_and_charges,
						submit_invoices=bool(self.submit_invoices),
						update_stock=bool(self.update_stock),
						skip_existing=bool(self.skip_existing),
						force_return=force_ret,
						default_item_group=self.default_item_group,
						default_supplier_group=self.default_supplier_group,
						max_records=int(self.max_records_per_run or 0),
						start_idx=cur_row_idx,
						time_budget_cb=time_budget_reached,
						progress_cb=publish_progress,
						should_stop_cb=should_stop,
					)
				elif stage in ("Sales Invoice", "Sales Return"):
					res = import_invoices(
						stage=stage,
						main_file_path=main_path,
						child_file_path=child_path,
						company=self.company,
						tax_mode=self.tax_mode or "Both (Auto-detect per row)",
						tax_template=self.sales_taxes_and_charges_template,
						submit_invoices=bool(self.submit_invoices),
						update_stock=bool(self.update_stock),
						skip_existing=bool(self.skip_existing),
						force_return=force_ret,
						default_item_group=self.default_item_group,
						default_customer_group=self.default_customer_group,
						max_records=int(self.max_records_per_run or 0),
						start_idx=cur_row_idx,
						time_budget_cb=time_budget_reached,
						progress_cb=publish_progress,
						should_stop_cb=should_stop,
					)
				else:
					continue

				if cur_row_idx == 0:
					total_records += res["total"]
				total_imported += res["imported"]
				total_skipped += res["skipped"]
				total_failed += res["failed"]
				stage_line = _("{0}: imported={1}, skipped={2}, failed={3}").format(
					_(stage), res["imported"], res["skipped"], res["failed"]
				)
				if res.get("timed_out_batch"):
					stage_line += f" (batch @{res['next_row_idx']}/{res['total']})"
				summary_lines.append(stage_line)

				# Persist per-stage progress & logs immediately so errors are visible right away
				if frappe.db.exists(self.doctype, self.name):
					self.reload()
					result_field = stage_field_map.get(stage)
					if result_field:
						self.set(result_field, stage_line)
					self.total_records = total_records
					self.imported_records = total_imported
					self.skipped_records = total_skipped
					self.failed_records = total_failed
					self.validation_summary = "\n".join(summary_lines)
					if res["logs"]:
						self._append_logs(res["logs"])
					self.save(ignore_permissions=True)
					frappe.db.commit()

					# Notify UI immediately so the user sees stage results & errors live while next stage runs
					frappe.publish_realtime(
						"mubtkir_import_progress",
						{"docname": self.name, "stage_done": True},
						user=self.modified_by,
					)

				if should_stop() or (self.stop_on_stage_error and res["failed"] > 0):
					stopped_early = True
					break

				if res.get("timed_out_batch") and int(self.max_records_per_run or 0) == 0:
					next_r = res["next_row_idx"]
					chained_next = True
					frappe.enqueue_doc(
						self.doctype,
						self.name,
						"run_import_job",
						queue="long",
						timeout=3600,
						enqueue_after_commit=True,
						job_id=f"mubtkir_import_{self.name}_s{cur_stage_idx}_r{next_r}",
						deduplicate=True,
						stage_idx=cur_stage_idx,
						row_idx=next_r,
					)
					frappe.db.commit()
					return

			if frappe.db.exists(self.doctype, self.name):
				self.reload()
				if stopped_early:
					self.status = "Stopped on Stage Error"
				elif total_failed > 0:
					self.status = "Completed with Errors"
				else:
					self.status = "Completed"
				self.save(ignore_permissions=True)
				frappe.db.commit()
		except Exception as exc:
			if frappe.db.exists(self.doctype, self.name):
				self.reload()
				if frappe.cache().get_value(f"mubtkir_import_stop_{self.name}") or self.status == "Stopped on Stage Error":
					self.status = "Stopped on Stage Error"
				else:
					frappe.log_error(frappe.get_traceback(), f"Mubtkir Import Failed: {self.name}")
					self.status = "Failed"
					self.validation_summary = _("Fatal error: {0}").format(str(exc)[:300])
				self.save(ignore_permissions=True)
				frappe.db.commit()
		finally:
			frappe.local.lang = prev_lang
			frappe.flags.in_import = prev_in_import
			frappe.flags.mute_emails = prev_mute_emails
			if not chained_next:
				frappe.publish_realtime(
					"mubtkir_import_progress",
					{"docname": self.name, "done": True},
					user=self.modified_by,
				)


def _signal_stop_job(docname: str):
	"""Set Redis stop flag and send RQ stop command to this or any active mubtkir_import job."""
	frappe.cache().set_value(f"mubtkir_import_stop_{docname}", 1, expires_in_sec=3600)
	try:
		from rq.command import send_stop_job_command
		from rq.registry import StartedJobRegistry
		from frappe.utils.background_jobs import get_queue, get_redis_conn

		conn = get_redis_conn()
		target_ids = {f"{frappe.local.site}::mubtkir_import_{docname}", f"mubtkir_import_{docname}"}
		q = get_queue("long")
		for jid in q.get_job_ids():
			if jid in target_ids or f"{frappe.local.site}::mubtkir_import_" in jid or jid.startswith("mubtkir_import_"):
				try:
					q.remove(jid)
				except Exception:
					pass
		for jid in StartedJobRegistry(queue=q).get_job_ids():
			if jid in target_ids or f"{frappe.local.site}::mubtkir_import_" in jid or jid.startswith("mubtkir_import_"):
				target_ids.add(jid)
		for jid in target_ids:
			try:
				send_stop_job_command(conn, jid)
			except Exception:
				pass
	except Exception:
		pass


@frappe.whitelist()
def force_stop_import(docname: str):
	"""Immediately signal the running import job to stop without requiring full doc payload."""
	if not frappe.has_permission("Mubtkir Import Tool", "write", doc=docname):
		frappe.throw(_("Not permitted to stop import."), frappe.PermissionError)
	_signal_stop_job(docname)
	if frappe.db.exists("Mubtkir Import Tool", docname):
		frappe.db.set_value("Mubtkir Import Tool", docname, "status", "Stopped on Stage Error", update_modified=False)
		frappe.db.commit()
	return {"status": "Stopped on Stage Error", "message": _("Stop signal sent to import job.")}
