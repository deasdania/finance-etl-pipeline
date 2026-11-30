"""sales_detail: leave gl.note empty instead of repeating the service name

``gl.note`` carries the note the source document itself states — for the Zahir
modules that is ``line_items[].note``, and where the source states none the
column stays empty rather than being filled with a label derived from the chart
of accounts. ``sales_detail`` is imported from a workbook that has no note
column at all, so its journal now posts ``note`` as NULL; the service name it
used to carry is still on every row in ``description`` and ``coa_name``.

Only the ``note`` value changes: the procedure is otherwise the one created in
b73f2d95c1ae, and ``v_service`` is dropped with its last reader. Existing rows
are cleared here too, since the triggers only re-post an invoice when its
``sales_detail`` rows change.

Revision ID: f92a4c1d6b30
Revises: e84c2b6d5019
Create Date: 2026-09-08 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'f92a4c1d6b30'
down_revision: Union[str, None] = 'e84c2b6d5019'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_GL_COLUMNS = """module,type,ref_key,ref_no,date,contact,description,note,dept_code,department,
      project,debit,credit,amount,account_code,coa_name,source_id,source_line_id,
      currency,original_currency,exchange_rate,status,created_at,created_by,coa_code,reporting"""

# gl stores a shortened account code: dashes dropped, trailing zeros trimmed.
_SHORT = "TRIM(TRAILING '0' FROM REPLACE({col}, '-', ''))"


def _procedure(note_head: str, note_line: str, service: bool) -> str:
    """The posting procedure, parameterised on what lands in ``gl.note``.

    ``service`` keeps the ``v_service`` variable and its read, which only the
    old note expression needs.
    """
    declare_service = "DECLARE v_service VARCHAR(260); " if service else ""
    select_service = ", service" if service else ""
    into_service = ", v_service" if service else ""
    return f"""
CREATE PROCEDURE sp_sales_detail_post(IN p_ref VARCHAR(100))
BEGIN
  DECLARE v_date DATE; DECLARE v_contact VARCHAR(200); DECLARE v_dept VARCHAR(200);
  DECLARE v_desc TEXT; {declare_service}DECLARE v_status VARCHAR(50);
  DECLARE v_dept_code VARCHAR(100);
  DECLARE v_created DATETIME; DECLARE v_curr VARCHAR(10); DECLARE v_rate DECIMAL(18,6);
  DECLARE v_sub DECIMAL(18,2); DECLARE v_tax DECIMAL(18,2); DECLARE v_missing INT;
  DECLARE v_ar VARCHAR(50); DECLARE v_code VARCHAR(50);
  DECLARE v_name VARCHAR(200); DECLARE v_rep VARCHAR(50);

  DELETE FROM gl WHERE type='sales_detail' AND source_id = p_ref;

  IF EXISTS (SELECT 1 FROM sales_detail WHERE ref_no = p_ref) THEN
    SELECT COUNT(*) INTO v_missing FROM sales_detail s
      LEFT JOIN coa c ON c.account_name = s.account
     WHERE s.ref_no = p_ref AND c.account_code IS NULL;
    IF v_missing > 0 THEN
      SIGNAL SQLSTATE '45000'
        SET MESSAGE_TEXT = 'sales_detail: revenue account not found in coa';
    END IF;

    -- Invoice-level rows inherit their narrative from the largest line.
    SELECT date, contact, dept, dept_code, description{select_service}, status, created_at,
           COALESCE(currency,'IDR'), COALESCE(exchange_rate,1)
      INTO v_date, v_contact, v_dept, v_dept_code, v_desc{into_service}, v_status,
           v_created, v_curr, v_rate
      FROM sales_detail WHERE ref_no = p_ref
     ORDER BY subtotal DESC, service_code DESC LIMIT 1;

    SELECT SUM(subtotal), SUM(tax) INTO v_sub, v_tax
      FROM sales_detail WHERE ref_no = p_ref;

    -- The only account the currency changes.
    SET v_ar = IF(UPPER(v_curr)='IDR', '1121-11-000', '1121-12-000');
    SELECT {_SHORT.format(col='account_code')}, account_name, reporting
      INTO v_code, v_name, v_rep FROM coa WHERE account_code = v_ar LIMIT 1;

    INSERT INTO gl ({_GL_COLUMNS})
    VALUES ('sales_detail','sales_detail',p_ref,p_ref,v_date,v_contact,v_desc,{note_head},v_dept_code,v_dept,
      NULL,v_sub+v_tax,0,v_sub+v_tax,v_code,v_name,p_ref,CONCAT(p_ref,'#AR'),
      v_curr,(v_sub+v_tax)/v_rate,v_rate,v_status,v_created,NULL,v_ar,v_rep);

    INSERT INTO gl ({_GL_COLUMNS})
    SELECT 'sales_detail','sales_detail',p_ref,p_ref,v_date,v_contact,s.description,{note_line},
      s.dept_code,s.dept,NULL,0,s.subtotal,-s.subtotal,
      {_SHORT.format(col='c.account_code')},c.account_name,
      p_ref,CONCAT(p_ref,'#',s.service_code),v_curr,-s.subtotal/v_rate,v_rate,
      v_status,v_created,NULL,c.account_code,c.reporting
    FROM sales_detail s JOIN coa c ON c.account_name = s.account
    WHERE s.ref_no = p_ref;

    IF v_tax <> 0 THEN
      SELECT {_SHORT.format(col='account_code')}, account_name, reporting
        INTO v_code, v_name, v_rep FROM coa WHERE account_code='2124-11-000' LIMIT 1;
      INSERT INTO gl ({_GL_COLUMNS})
      VALUES ('sales_detail','sales_detail',p_ref,p_ref,v_date,v_contact,v_desc,{note_head},v_dept_code,v_dept,
        NULL,0,v_tax,-v_tax,v_code,v_name,p_ref,CONCAT(p_ref,'#VAT'),
        v_curr,-v_tax/v_rate,v_rate,v_status,v_created,NULL,'2124-11-000',v_rep);
    END IF;
  END IF;
END
"""


def upgrade() -> None:
    op.execute("DROP PROCEDURE IF EXISTS sp_sales_detail_post")
    op.execute(_procedure(note_head="NULL", note_line="NULL", service=False))
    op.execute("UPDATE gl SET note = NULL WHERE type = 'sales_detail' AND note IS NOT NULL")


def downgrade() -> None:
    op.execute("DROP PROCEDURE IF EXISTS sp_sales_detail_post")
    op.execute(_procedure(note_head="v_service", note_line="s.service", service=True))
    op.execute("""
        UPDATE gl g
          JOIN sales_detail s ON s.ref_no = g.source_id
                            AND g.source_line_id = CONCAT(g.source_id, '#', s.service_code)
           SET g.note = s.service
         WHERE g.type = 'sales_detail'
    """)
    # The invoice-level rows (#AR, #VAT) take the largest line's service.
    op.execute("""
        UPDATE gl g
          JOIN (SELECT ref_no, SUBSTRING_INDEX(
                         GROUP_CONCAT(service ORDER BY subtotal DESC, service_code DESC), ',', 1) AS service
                  FROM sales_detail GROUP BY ref_no) h ON h.ref_no = g.source_id
           SET g.note = h.service
         WHERE g.type = 'sales_detail'
           AND g.source_line_id IN (CONCAT(g.source_id, '#AR'), CONCAT(g.source_id, '#VAT'))
    """)
