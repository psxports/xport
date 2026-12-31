#include "psx.h"
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <string.h>

static void close_value(float actual, double expected)
{
    assert(fabs((double)actual - expected) <= 0.00001 * (1.0 + fabs(expected)));
}

static void close_vector(const VECTORF *actual, const VECTORF *expected)
{
    close_value(actual->vx, expected->vx);
    close_value(actual->vy, expected->vy);
    close_value(actual->vz, expected->vz);
}

static void close_matrix(const MATRIXF *actual, const MATRIXF *expected)
{
    for (uint32 row = 0; row < 3; ++row)
        for (uint32 column = 0; column < 3; ++column)
            close_value(actual->m[row][column], expected->m[row][column]);
    for (uint32 row = 0; row < 3; ++row)
        close_value(actual->t[row], expected->t[row]);
}

static VECTORF rotate_reference(VECTORF point, VECTORF angles, sint32 yxz)
{
    double x = point.vx, y = point.vy, z = point.vz;
    double tx, ty, tz;
    tx = cos(angles.vz) * x - sin(angles.vz) * y;
    ty = sin(angles.vz) * x + cos(angles.vz) * y;
    x = tx;
    y = ty;
    if (yxz)
    {
        ty = cos(angles.vx) * y - sin(angles.vx) * z;
        tz = sin(angles.vx) * y + cos(angles.vx) * z;
        y = ty;
        z = tz;
    }
    tx = cos(angles.vy) * x + sin(angles.vy) * z;
    tz = -sin(angles.vy) * x + cos(angles.vy) * z;
    x = tx;
    z = tz;
    if (!yxz)
    {
        ty = cos(angles.vx) * y - sin(angles.vx) * z;
        tz = sin(angles.vx) * y + cos(angles.vx) * z;
        y = ty;
        z = tz;
    }
    return (VECTORF){(float)x, (float)y, (float)z};
}

int main(void)
{
    MATRIXF identity;
    const VECTORF source = {2.25f, -3.5f, 7.125f};
    VECTORF zero = {0}, result;
    IdentityMatrixf(&identity);
    ApplyMatrixf(&identity, &source, &result);
    close_vector(&result, &source);
    close_value(NormalizeVectorf(&zero, &zero), 0);
    close_vector(&zero, &(VECTORF){0});
    {
        VECTORF x = {1, 0, 0}, y = {0, 1, 0};
        OuterProductf(&x, &y, &result);
        close_vector(&result, &(VECTORF){0, 0, 1});
        OuterProductf(&x, &y, &x);
        close_vector(&x, &result);
        OuterProductf(&(VECTORF){1, 0, 0}, &y, &y);
        close_vector(&y, &result);
    }
    for (sint32 idx = 0; idx < 1024; ++idx)
    {
        VECTORF angles = {idx * 0.005f, idx * -0.003f, idx * 0.002f};
        VECTORF other = {idx * -0.001f, idx * 0.007f, idx * 0.004f};
        VECTORF translation = {idx * 0.25f, idx * -0.375f, idx * 0.125f};
        MATRIXF a = identity, b = identity, combined, alias, inverse = identity;
        VECTORF first, second, expected;
        for (sint32 yxz = 0; yxz < 2; ++yxz)
        {
            TransMatrixf(&a, &translation);
            if (yxz) RotMatrixYXZf(&angles, &a);
            else RotMatrixf(&angles, &a);
            close_value(a.t[0], translation.vx);
            close_value(a.t[1], translation.vy);
            close_value(a.t[2], translation.vz);
            expected = rotate_reference(source, angles, yxz);
            ApplyMatrixf(&a, &source, &result);
            close_vector(&result, &expected);
            first = source;
            ApplyMatrixf(&a, &first, &first);
            close_vector(&first, &expected);
            TransposeMatrixf(&a, &inverse);
            ApplyMatrixf(&inverse, &result, &result);
            close_vector(&result, &source);
            alias = a;
            TransposeMatrixf(&alias, &alias);
            inverse.t[0] = a.t[0]; inverse.t[1] = a.t[1]; inverse.t[2] = a.t[2];
            close_matrix(&alias, &inverse);
        }
        RotMatrixf(&other, &b);
        TransMatrixf(&b, &(VECTORF){3.75f, -8.125f, 11.5f});
        CompMatrixf(&a, &b, &combined);
        RotTransf(&b, &source, &first);
        RotTransf(&a, &first, &second);
        RotTransf(&combined, &source, &result);
        close_vector(&result, &second);
        alias = a; CompMatrixf(&alias, &b, &alias); close_matrix(&alias, &combined);
        alias = b; CompMatrixf(&a, &alias, &alias); close_matrix(&alias, &combined);
        combined = identity;
        MulMatrix0f(&a, &b, &combined);
        ApplyMatrixf(&b, &source, &first);
        ApplyMatrixf(&a, &first, &second);
        ApplyMatrixf(&combined, &source, &result);
        close_vector(&result, &second);
        alias = a; MulMatrixf(&alias, &b);
        memcpy(combined.t, a.t, sizeof(a.t)); close_matrix(&alias, &combined);
        alias = b; MulMatrix2f(&a, &alias);
        memcpy(combined.t, b.t, sizeof(b.t)); close_matrix(&alias, &combined);
        close_value(NormalizeVectorf(&source, &result), sqrt(2.25 * 2.25 + 3.5 * 3.5 + 7.125 * 7.125));
        close_value(result.vx * result.vx + result.vy * result.vy + result.vz * result.vz, 1);
    }
    {
        float clip[4];
        MATRIXF scaled = identity;
        ScaleMatrixf(&scaled, &(VECTORF){2, 3, 4});
        ApplyMatrixf(&scaled, &source, &result);
        close_vector(&result, &(VECTORF){4.5f, -10.5f, 28.5f});
        RotTransPersf(&identity, &(VECTORF){1.25f, 2.5f, 16}, 1.5f, 2, 16, 16000, clip);
        close_value(clip[0], 1.875); close_value(clip[1], -5); close_value(clip[2] / clip[3], -1);
        RotTransPersf(&identity, &(VECTORF){0, 0, 16000}, 1, 1, 16, 16000, clip);
        close_value(clip[2] / clip[3], 1);
        RotTransPersf(&identity, &(VECTORF){0, 0, -1}, 1, 1, 16, 16000, clip);
        assert(clip[3] == -1);
    }
    for (sint32 idx = 0; idx < 1024; ++idx)
    {
        float x = idx * 0.005f, y = idx * -0.003f, z = idx * 0.002f;
        QUATF qx = {{sinf(x / 2), 0, 0, cosf(x / 2)}};
        QUATF qy = {{0, sinf(y / 2), 0, cosf(y / 2)}};
        QUATF qz = {{0, 0, sinf(z / 2), cosf(z / 2)}};
        QUATF q, alias, normalized;
        MATRIXF matrix = identity, expected = identity;
        VECTORF angles = {x, y, z};
        MulQuatf(&qx, &qy, &q);
        alias = qx; MulQuatf(&alias, &qy, &alias);
        for (uint32 component = 0; component < 4; ++component) close_value(alias.v[component], q.v[component]);
        alias = qy; MulQuatf(&qx, &alias, &alias);
        for (uint32 component = 0; component < 4; ++component) close_value(alias.v[component], q.v[component]);
        MulQuatf(&q, &qz, &q);
        QuatMatrixf(&q, &matrix);
        RotMatrixf(&angles, &expected);
        close_matrix(&matrix, &expected);
        for (uint32 component = 0; component < 4; ++component) q.v[component] *= 3.75f;
        close_value(NormalizeQuatf(&q, &normalized), 3.75);
        QuatMatrixf(&q, &matrix);
        close_matrix(&matrix, &expected);
    }
    {
        QUATF q = {{0}};
        MATRIXF matrix = identity;
        close_value(NormalizeQuatf(&q, &q), 0);
        close_value(q.w, 1);
        QuatMatrixf(&q, &matrix);
        close_matrix(&matrix, &identity);
        assert(sizeof(VEC3F) == 3 * sizeof(float));
        assert(sizeof(QUATF) == 4 * sizeof(float));
    }
    puts("PASS: Float matrix order, composition, aliasing, fractional vectors, scale, normalization, clip planes and quaternion poses");
    return 0;
}
