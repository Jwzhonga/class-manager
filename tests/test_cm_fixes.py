"""班级管理系统修复回归测试（在实例库副本上运行，勿对生产库直接跑）

运行：cd /tmp/cm_fix && /Library/Developer/CommandLineTools/usr/bin/python3 -m unittest tests.test_cm_fixes -v
"""
import io
import os
import sys
import unittest
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.pop('TRIM_PKGVAR', None)
os.chdir(ROOT)

import app as m  # noqa: E402

CSRF = 'testtoken'
CUR_SEM = 2
OTHER_SEM = 1


class CmFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = m.app
        cls.app.config['TESTING'] = True
        cls.client = cls.app.test_client()

    def setUp(self):
        with self.client.session_transaction() as s:
            s['user_id'] = 1
            s['semester_id'] = CUR_SEM
            s['username'] = 'admin'
            s['_csrf_token'] = CSRF

    def post(self, url, data=None, **kw):
        d = dict(data or {})
        d.setdefault('_csrf', CSRF)
        return self.client.post(url, data=d, **kw)

    # ---------- helpers ----------
    def user_ctx(self):
        """进入 app_context 并切到 u1 业务库"""
        ctx = self.app.app_context()
        ctx.push()
        m.switch_to_user_db(1)
        return ctx

    # ---------- tests ----------
    def test_pages_ok(self):
        for u in ('/', '/students', '/grades', '/training', '/teaching', '/schedule', '/attendance'):
            r = self.client.get(u)
            self.assertEqual(r.status_code, 200, u)

    def test_pdf_exports_removed(self):
        # 这些导出入口不再接受 pdf（传 format=pdf 也走 xlsx，不报 500）
        r = self.client.get('/export/grades?subject=新能源汽车故障诊断')
        self.assertEqual(r.status_code, 200)
        self.assertIn('spreadsheetml', r.headers.get('Content-Type', ''))
        for u in ('/export/discipline?format=pdf', '/export/training?format=pdf',
                  '/export/schedule?format=pdf', '/export/attendance?format=pdf'):
            r = self.client.get(u)
            self.assertEqual(r.status_code, 200, u)
            self.assertIn('spreadsheetml', r.headers.get('Content-Type', ''), u)

    def test_grade_save_rejects_other_semester_student(self):
        ctx = self.user_ctx()
        try:
            other = m.Student.query.filter_by(semester_id=OTHER_SEM).first()
            self.assertIsNotNone(other)
            oid = other.id
            subj = m.Subject.query.filter_by(semester_id=CUR_SEM, source='grade').first()
            self.assertIsNotNone(subj)
            r = self.post('/grades/save', {'subject': subj.name, f'perf_{oid}': '88'})
            self.assertIn(r.status_code, (302, 200))
            self.assertEqual(m.Grade.query.filter_by(student_id=oid).count(), 0)
        finally:
            ctx.pop()

    def test_student_edit_rejects_other_semester(self):
        ctx = self.user_ctx()
        try:
            other = m.Student.query.filter_by(semester_id=OTHER_SEM).first()
            old_name = other.name
            r = self.post(f'/students/{other.id}/edit', {'name': '篡改测试'}, follow_redirects=False)
            self.assertEqual(r.status_code, 302)
            m.db.session.expire_all()
            self.assertEqual(m.db.session.get(m.Student, other.id).name, old_name)
        finally:
            ctx.pop()

    def test_batch_withdraw_rejects_other_semester(self):
        ctx = self.user_ctx()
        try:
            other = m.Student.query.filter_by(semester_id=OTHER_SEM, status='active').first()
            if not other:
                self.skipTest('no active other-semester student')
            oid = other.id
            r = self.post('/students/withdraw', {'ids': str(oid), f'reason_{oid}': 'test'})
            self.assertEqual(r.status_code, 302)
            self.assertEqual(m.db.session.get(m.Student, oid).status, 'active')
        finally:
            ctx.pop()

    def test_teaching_grades_can_clear_to_zero_and_rejects_cross_course(self):
        ctx = self.user_ctx()
        try:
            s1 = m.Subject(name='__测试课程1', source='teaching', semester_id=CUR_SEM)
            s2 = m.Subject(name='__测试课程2', source='teaching', semester_id=CUR_SEM)
            m.db.session.add_all([s1, s2]); m.db.session.commit()
            cs1 = m.CourseStudent(name='测试生1', course_id=s1.id, semester_id=CUR_SEM)
            cs2 = m.CourseStudent(name='测试生2', course_id=s2.id, semester_id=CUR_SEM)
            m.db.session.add_all([cs1, cs2]); m.db.session.commit()
            g1 = m.TeachingGrade(course_student_id=cs1.id, course_id=s1.id, semester_id=CUR_SEM,
                                 performance_score=80, homework_score=80, notes_score=80, exam_score=80)
            m.db.session.add(g1); m.db.session.commit()
            s1_id, s2_id, cs1_id, cs2_id = s1.id, s2.id, cs1.id, cs2.id
        finally:
            ctx.pop()
        # 清零必须生效
        self.post(f'/teaching/{s1_id}/grades/save', {
            f'perf_{cs1_id}': '0', f'hw_{cs1_id}': '0', f'notes_{cs1_id}': '0', f'exam_{cs1_id}': '0',
            # 跨课程 cs 提交应被忽略
            f'perf_{cs2_id}': '99', f'hw_{cs2_id}': '99', f'notes_{cs2_id}': '99', f'exam_{cs2_id}': '99',
        })
        ctx = self.user_ctx()
        try:
            g = m.TeachingGrade.query.filter_by(course_student_id=cs1_id, course_id=s1_id).first()
            self.assertIsNotNone(g)
            self.assertEqual(g.comprehensive_score, 0)
            self.assertEqual(m.TeachingGrade.query.filter_by(course_student_id=cs2_id, course_id=s1_id).count(), 0)
            # cleanup
            m.TeachingGrade.query.filter_by(course_student_id=cs1_id).delete()
            m.CourseStudent.query.filter_by(id=cs1_id).delete()
            m.CourseStudent.query.filter_by(id=cs2_id).delete()
            m.Subject.query.filter_by(id=s1_id).delete()
            m.Subject.query.filter_by(id=s2_id).delete()
            m.db.session.commit()
        finally:
            ctx.pop()

    def test_schedule_parse_empty_keeps_old_schedule(self):
        ctx = self.user_ctx()
        try:
            before = m.Schedule.query.filter_by(semester_id=CUR_SEM).count()
        finally:
            ctx.pop()
        from openpyxl import Workbook
        d = os.path.join(ROOT, 'static', 'uploads')
        os.makedirs(d, exist_ok=True)
        fp = os.path.join(d, '__test_bad_schedule__.xlsx')
        wb = Workbook(); ws = wb.active
        ws.append(['不是课表']); ws.append(['随便什么', '内容'])
        wb.save(fp)
        with self.client.session_transaction() as s:
            s['excel_path'] = fp
            s['excel_name'] = 'bad.xlsx'
        r = self.post('/schedule/parse_sheet', {'sheet_name': 'Sheet'})
        self.assertEqual(r.status_code, 302)
        ctx = self.user_ctx()
        try:
            after = m.Schedule.query.filter_by(semester_id=CUR_SEM).count()
            self.assertEqual(before, after)
        finally:
            ctx.pop()
        if os.path.exists(fp):
            os.remove(fp)

    def test_dormitory_export_excludes_withdrawn(self):
        ctx = self.user_ctx()
        try:
            a = m.Student(name='__在校甲', student_id='__T1', semester_id=CUR_SEM,
                          status='active', dormitory='__D101')
            b = m.Student(name='__流失乙', student_id='__T2', semester_id=CUR_SEM,
                          status='withdrawn', dormitory='__D202')
            m.db.session.add_all([a, b]); m.db.session.commit()
            aid, bid = a.id, b.id
        finally:
            ctx.pop()
        r = self.client.get('/export/dormitory')
        self.assertEqual(r.status_code, 200)
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(r.data))
        names = [c.value for row in wb.active.iter_rows() for c in row]
        self.assertIn('__在校甲', names)
        self.assertNotIn('__流失乙', names)
        ctx = self.user_ctx()
        try:
            m.Student.query.filter_by(id=aid).delete()
            m.Student.query.filter_by(id=bid).delete()
            m.db.session.commit()
        finally:
            ctx.pop()

    def test_discipline_export_unmatched_student_empty(self):
        ctx = self.user_ctx()
        try:
            st = m.Student.query.filter_by(semester_id=CUR_SEM).first()
            dis = m.Discipline(student_id=st.id, incident_date=date.today(), reason='__测试处分',
                               punishment='警告', semester_id=CUR_SEM)
            m.db.session.add(dis); m.db.session.commit()
            did = dis.id
        finally:
            ctx.pop()
        r = self.client.get('/export/discipline?student=绝对不存在的学生名XYZ')
        self.assertEqual(r.status_code, 200)
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(r.data))
        texts = [str(c.value) for row in wb.active.iter_rows() for c in row if c.value]
        self.assertNotIn('__测试处分', texts)
        ctx = self.user_ctx()
        try:
            m.Discipline.query.filter_by(id=did).delete()
            m.db.session.commit()
        finally:
            ctx.pop()

    def test_delete_duplicate_name_student_keeps_course_student(self):
        ctx = self.user_ctx()
        try:
            s1 = m.Subject(name='__同名测试课', source='teaching', semester_id=CUR_SEM)
            m.db.session.add(s1); m.db.session.commit()
            cs = m.CourseStudent(name='__同名同学', course_id=s1.id, semester_id=CUR_SEM)
            m.db.session.add(cs); m.db.session.commit()
            a = m.Student(name='__同名同学', student_id='__T3', semester_id=CUR_SEM)
            b = m.Student(name='__同名同学', student_id='__T4', semester_id=CUR_SEM)
            m.db.session.add_all([a, b]); m.db.session.commit()
            sid_a, sid_b, cs_id, sub_id = a.id, b.id, cs.id, s1.id
        finally:
            ctx.pop()
        r = self.post(f'/students/{sid_a}/delete', {})
        self.assertEqual(r.status_code, 302)
        ctx = self.user_ctx()
        try:
            self.assertIsNotNone(m.db.session.get(m.CourseStudent, cs_id))
            # cleanup
            m.Student.query.filter_by(id=sid_b).delete()
            m.CourseStudent.query.filter_by(id=cs_id).delete()
            m.Subject.query.filter_by(id=sub_id).delete()
            m.db.session.commit()
        finally:
            ctx.pop()

    def test_templates_have_no_pdf_links(self):
        for f in os.listdir(os.path.join(ROOT, 'templates')):
            if f.endswith('.html'):
                with open(os.path.join(ROOT, 'templates', f), encoding='utf-8') as fp:
                    t = fp.read()
                self.assertNotIn('format=pdf', t, f)

    def test_upload_ownership_check(self):
        # 未被当前用户任何记录引用的 uploads 文件 → 404；被引用的 → 200
        ctx = self.user_ctx()
        try:
            d = os.path.join(ROOT, 'static', 'uploads')
            os.makedirs(d, exist_ok=True)
            fn = '__unowned_test__.txt'
            fp = os.path.join(d, fn)
            with open(fp, 'w') as fh:
                fh.write('hello')
            st = m.Student.query.filter_by(semester_id=CUR_SEM).first()
            att = m.Attendance(student_id=st.id, date=date.today(), status='late',
                               period=1, image_path='uploads/' + fn, semester_id=CUR_SEM)
            # 先不建记录 → 404
            r = self.client.get('/static/uploads/' + fn)
            self.assertEqual(r.status_code, 404)
            m.db.session.add(att)
            m.db.session.commit()
            aid = att.id
        finally:
            ctx.pop()
        r = self.client.get('/static/uploads/' + fn)
        self.assertEqual(r.status_code, 200)
        ctx = self.user_ctx()
        try:
            m.Attendance.query.filter_by(id=aid).delete()
            m.db.session.commit()
        finally:
            ctx.pop()
        if os.path.exists(fp):
            os.remove(fp)

    def test_training_pages_ok(self):
        r = self.client.get('/training/stats')
        self.assertEqual(r.status_code, 200)
        r = self.client.get('/export/training')
        self.assertEqual(r.status_code, 200)


if __name__ == '__main__':
    unittest.main()
