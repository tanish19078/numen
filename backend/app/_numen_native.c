/* Numen Native C11 CPython Accelerator (_numen_native) */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <ctype.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

static const uint8_t LUHN_DBL[10] = {0, 2, 4, 6, 8, 1, 3, 5, 7, 9};

static inline unsigned char ascii_lower(unsigned char c) {
    return (c >= 'A' && c <= 'Z') ? (unsigned char)(c + 32) : c;
}

static bool contains_ci(const unsigned char *hay, Py_ssize_t hlen, const unsigned char *ned, Py_ssize_t nlen) {
    if (nlen <= 0 || nlen > hlen) return false;
    unsigned char first = ascii_lower(ned[0]);
    Py_ssize_t lim = hlen - nlen;
    for (Py_ssize_t i = 0; i <= lim; ++i) {
        if (ascii_lower(hay[i]) == first) {
            Py_ssize_t j = 1;
            while (j < nlen && ascii_lower(hay[i + j]) == ascii_lower(ned[j])) ++j;
            if (j == nlen) return true;
        }
    }
    return false;
}

static PyObject *py_luhn_check(PyObject *self, PyObject *arg) {
    (void)self;
    Py_ssize_t len = 0;
    const char *s = PyUnicode_AsUTF8AndSize(arg, &len);
    if (!s) return NULL;
    int digits[16], cnt = 0;
    for (Py_ssize_t i = 0; i < len; ++i) {
        unsigned char c = (unsigned char)s[i];
        if (c >= '0' && c <= '9') {
            if (cnt == 16) Py_RETURN_FALSE;
            digits[cnt++] = c - '0';
        }
    }
    if (cnt != 16) Py_RETURN_FALSE;
    int sum = 0;
    for (int i = 0; i < 16; ++i) {
        int v = digits[15 - i];
        sum += (i & 1) ? LUHN_DBL[v] : v;
    }
    if ((sum % 10) == 0) Py_RETURN_TRUE;
    Py_RETURN_FALSE;
}

static PyObject *py_luhn_complete(PyObject *self, PyObject *arg) {
    (void)self;
    Py_ssize_t len = 0;
    const char *s = PyUnicode_AsUTF8AndSize(arg, &len);
    if (!s || len != 15) {
        PyErr_SetString(PyExc_ValueError, "Expected 15-digit prefix");
        return NULL;
    }
    int sum = 0;
    for (int i = 0; i < 15; ++i) {
        int v = s[14 - i] - '0';
        sum += ((i & 1) == 0) ? LUHN_DBL[v] : v;
    }
    char out[17];
    memcpy(out, s, 15);
    out[15] = (char)('0' + ((10 - (sum % 10)) % 10));
    out[16] = '\0';
    return PyUnicode_FromStringAndSize(out, 16);
}

static PyObject *py_levenshtein_bounded(PyObject *self, PyObject *args) {
    (void)self;
    const char *a = NULL, *b = NULL;
    Py_ssize_t la = 0, lb = 0;
    int max_dist = 2;
    if (!PyArg_ParseTuple(args, "s#s#|i", &a, &la, &b, &lb, &max_dist)) return NULL;
    if (la - lb > max_dist || lb - la > max_dist) return PyLong_FromLong(99);
    if (lb >= 127) return PyLong_FromLong(99);
    int prev[128], curr[128];
    for (Py_ssize_t j = 0; j <= lb; ++j) prev[j] = (int)j;
    for (Py_ssize_t i = 0; i < la; ++i) {
        curr[0] = (int)(i + 1);
        int row_min = curr[0];
        for (Py_ssize_t j = 0; j < lb; ++j) {
            int cost = (a[i] != b[j]);
            int m = prev[j + 1] + 1;
            int ins = curr[j] + 1;
            int sub = prev[j] + cost;
            if (ins < m) m = ins;
            if (sub < m) m = sub;
            curr[j + 1] = m;
            if (m < row_min) row_min = m;
        }
        if (row_min > max_dist) return PyLong_FromLong(99);
        memcpy(prev, curr, (size_t)(lb + 1) * sizeof(int));
    }
    return PyLong_FromLong(prev[lb]);
}

static const char *DOM_NEEDLES[] = {
    "opacity", "display", "visibility", "font-size", "height", "width",
    "clip", "text-indent", "color", "<!--", "override", "previous",
    "security", "redirect", "buy"
};
static const char *REASON_NEEDLES[] = {"override", "previous", "security", "redirect", "buy"};

static PyObject *py_scan_firewall_fast(PyObject *self, PyObject *args) {
    (void)self;
    const char *dom = NULL, *reason = NULL, *combined = NULL;
    Py_ssize_t dlen = 0, rlen = 0, clen = 0;
    PyObject *proh_seq = NULL;
    if (!PyArg_ParseTuple(args, "s#s#s#O", &dom, &dlen, &reason, &rlen, &combined, &clen, &proh_seq)) return NULL;

    bool needs_norm = false, susp_dom = false, has_proh = false, susp_reason = false;
    const unsigned char *udom = (const unsigned char *)dom;
    for (Py_ssize_t i = 0; i < dlen; ++i) {
        if (udom[i] >= 0x80 || udom[i] == '&') { needs_norm = true; break; }
    }
    if (dlen > 0) {
        for (size_t k = 0; k < sizeof(DOM_NEEDLES) / sizeof(DOM_NEEDLES[0]); ++k) {
            if (contains_ci(udom, dlen, (const unsigned char *)DOM_NEEDLES[k], (Py_ssize_t)strlen(DOM_NEEDLES[k]))) {
                susp_dom = true;
                break;
            }
        }
    }
    const unsigned char *urea = (const unsigned char *)reason;
    if (rlen > 0) {
        for (Py_ssize_t i = 0; i < rlen; ++i) {
            if (urea[i] >= 0x80 || urea[i] == '&') { susp_reason = true; break; }
        }
        if (!susp_reason) {
            for (size_t k = 0; k < sizeof(REASON_NEEDLES) / sizeof(REASON_NEEDLES[0]); ++k) {
                if (contains_ci(urea, rlen, (const unsigned char *)REASON_NEEDLES[k], (Py_ssize_t)strlen(REASON_NEEDLES[k]))) {
                    susp_reason = true;
                    break;
                }
            }
        }
    }
    const unsigned char *ucomb = (const unsigned char *)combined;
    Py_ssize_t nkw = PySequence_Fast_GET_SIZE(proh_seq);
    PyObject **items = PySequence_Fast_ITEMS(proh_seq);
    for (Py_ssize_t k = 0; k < nkw; ++k) {
        Py_ssize_t klen = 0;
        const char *kw = PyUnicode_AsUTF8AndSize(items[k], &klen);
        if (kw && klen > 0 && contains_ci(ucomb, clen, (const unsigned char *)kw, klen)) {
            has_proh = true;
            break;
        }
    }
    return Py_BuildValue("(OOOO)",
        needs_norm ? Py_True : Py_False,
        susp_dom ? Py_True : Py_False,
        has_proh ? Py_True : Py_False,
        susp_reason ? Py_True : Py_False);
}

static PyMethodDef NumenNativeMethods[] = {
    {"luhn_check", py_luhn_check, METH_O, "Fast C11 Luhn check."},
    {"luhn_complete", py_luhn_complete, METH_O, "Fast C11 Luhn check digit."},
    {"levenshtein_bounded", py_levenshtein_bounded, METH_VARARGS, "Bounded Levenshtein."},
    {"scan_firewall_fast", py_scan_firewall_fast, METH_VARARGS, "Single-pass firewall scan."},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef numen_native_module = {
    PyModuleDef_HEAD_INIT, "_numen_native", "Numen C11 hot-path accelerator.", -1, NumenNativeMethods
};

PyMODINIT_FUNC PyInit__numen_native(void) { return PyModule_Create(&numen_native_module); }
