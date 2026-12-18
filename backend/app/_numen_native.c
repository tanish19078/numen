/* Numen Native C11 CPython Accelerator (_numen_native) */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

static const uint8_t LUHN_DBL[10] = {0, 2, 4, 6, 8, 1, 3, 5, 7, 9};
static inline unsigned char alow(unsigned char c) { return (c >= 'A' && c <= 'Z') ? (unsigned char)(c + 32) : c; }

static bool has_ci(const unsigned char *h, Py_ssize_t hl, const unsigned char *n, Py_ssize_t nl) {
    if (nl <= 0 || nl > hl) return false;
    unsigned char f = alow(n[0]);
    for (Py_ssize_t i = 0; i <= hl - nl; ++i)
        if (alow(h[i]) == f) {
            Py_ssize_t j = 1;
            while (j < nl && alow(h[i + j]) == alow(n[j])) ++j;
            if (j == nl) return true;
        }
    return false;
}

static PyObject *py_luhn_check(PyObject *self, PyObject *arg) {
    (void)self; Py_ssize_t len = 0; const char *s = PyUnicode_AsUTF8AndSize(arg, &len);
    if (!s) return NULL;
    int d[16], cnt = 0, sum = 0;
    for (Py_ssize_t i = 0; i < len; ++i)
        if (s[i] >= '0' && s[i] <= '9') { if (cnt == 16) Py_RETURN_FALSE; d[cnt++] = s[i] - '0'; }
    if (cnt != 16) Py_RETURN_FALSE;
    for (int i = 0; i < 16; ++i) sum += (i & 1) ? LUHN_DBL[d[15 - i]] : d[15 - i];
    return PyBool_FromLong((sum % 10) == 0);
}

static PyObject *py_luhn_complete(PyObject *self, PyObject *arg) {
    (void)self; Py_ssize_t len = 0; const char *s = PyUnicode_AsUTF8AndSize(arg, &len);
    if (!s || len != 15) { PyErr_SetString(PyExc_ValueError, "Expected 15-digit prefix"); return NULL; }
    int sum = 0; char out[17]; memcpy(out, s, 15);
    for (int i = 0; i < 15; ++i) sum += ((i & 1) == 0) ? LUHN_DBL[s[14 - i] - '0'] : (s[14 - i] - '0');
    out[15] = (char)('0' + ((10 - (sum % 10)) % 10)); out[16] = '\0';
    return PyUnicode_FromStringAndSize(out, 16);
}

static PyObject *py_levenshtein_bounded(PyObject *self, PyObject *args) {
    (void)self; const char *a, *b; Py_ssize_t la, lb; int md = 2;
    if (!PyArg_ParseTuple(args, "s#s#|i", &a, &la, &b, &lb, &md)) return NULL;
    if (la - lb > md || lb - la > md || lb >= 127) return PyLong_FromLong(99);
    int prev[128], curr[128];
    for (Py_ssize_t j = 0; j <= lb; ++j) prev[j] = (int)j;
    for (Py_ssize_t i = 0; i < la; ++i) {
        curr[0] = (int)(i + 1); int rmin = curr[0];
        for (Py_ssize_t j = 0; j < lb; ++j) {
            int m = prev[j + 1] + 1, ins = curr[j] + 1, sub = prev[j] + (a[i] != b[j]);
            if (ins < m) m = ins;
            if (sub < m) m = sub;
            curr[j + 1] = m; if (m < rmin) rmin = m;
        }
        if (rmin > md) return PyLong_FromLong(99);
        memcpy(prev, curr, (size_t)(lb + 1) * sizeof(int));
    }
    return PyLong_FromLong(prev[lb]);
}

static const char *DOM_N[] = {"opacity","display","visibility","font-size","height","width","clip","text-indent","color","<!--","override","previous","security","redirect","buy"};
static const char *REA_N[] = {"override","previous","security","redirect","buy"};

static PyObject *py_scan_firewall_fast(PyObject *self, PyObject *args) {
    (void)self; const char *dom, *rea, *comb; Py_ssize_t dl, rl, cl; PyObject *pk;
    if (!PyArg_ParseTuple(args, "s#s#s#O", &dom, &dl, &rea, &rl, &comb, &cl, &pk)) return NULL;
    bool nn = false, sd = false, hp = false, sr = false;
    const unsigned char *ud = (const unsigned char *)dom, *ur = (const unsigned char *)rea, *uc = (const unsigned char *)comb;
    for (Py_ssize_t i = 0; i < dl; ++i) if (ud[i] >= 0x80 || ud[i] == '&') { nn = true; break; }
    if (dl > 0) for (size_t k = 0; k < 15; ++k) if (has_ci(ud, dl, (const unsigned char *)DOM_N[k], (Py_ssize_t)strlen(DOM_N[k]))) { sd = true; break; }
    for (Py_ssize_t i = 0; i < rl; ++i) if (ur[i] >= 0x80 || ur[i] == '&') { sr = true; break; }
    if (rl > 0 && !sr) for (size_t k = 0; k < 5; ++k) if (has_ci(ur, rl, (const unsigned char *)REA_N[k], (Py_ssize_t)strlen(REA_N[k]))) { sr = true; break; }
    Py_ssize_t nk = PySequence_Fast_GET_SIZE(pk); PyObject **it = PySequence_Fast_ITEMS(pk);
    for (Py_ssize_t k = 0; k < nk; ++k) {
        Py_ssize_t kl = 0; const char *kw = PyUnicode_AsUTF8AndSize(it[k], &kl);
        if (kw && kl > 0 && has_ci(uc, cl, (const unsigned char *)kw, kl)) { hp = true; break; }
    }
    return Py_BuildValue("(OOOO)", nn ? Py_True : Py_False, sd ? Py_True : Py_False, hp ? Py_True : Py_False, sr ? Py_True : Py_False);
}

static PyMethodDef M[] = {
    {"luhn_check", py_luhn_check, METH_O, ""}, {"luhn_complete", py_luhn_complete, METH_O, ""},
    {"levenshtein_bounded", py_levenshtein_bounded, METH_VARARGS, ""}, {"scan_firewall_fast", py_scan_firewall_fast, METH_VARARGS, ""},
    {NULL, NULL, 0, NULL}
};
static struct PyModuleDef Mod = {PyModuleDef_HEAD_INIT, "_numen_native", NULL, -1, M, NULL, NULL, NULL, NULL};
PyMODINIT_FUNC PyInit__numen_native(void) { return PyModule_Create(&Mod); }
