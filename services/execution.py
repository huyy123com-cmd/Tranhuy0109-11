
"""M3 Theo dõi WIP, truy xuất và M4 Thu thập dữ liệu công đoạn."""

from db.database import fetch_one, query_df, transaction
from services import planning as P
from services.common import now_str


def stations_in_order(ma_san_pham):
    """Lấy danh sách trạm theo thứ tự quy trình."""
    return list(
        query_df(
            """
            SELECT ma_tram
            FROM quy_trinh
            WHERE ma_san_pham = ?
            ORDER BY thu_tu
            """,
            (ma_san_pham,),
        )["ma_tram"]
    )


def next_station(ma_lsx):
    """Trạm kế tiếp lệnh phải đi qua."""
    lsx = fetch_one(
        "SELECT ma_san_pham FROM lenh_san_xuat WHERE ma_lsx = ?",
        (ma_lsx,),
    )

    if lsx is None:
        raise ValueError(f"Không tìm thấy lệnh {ma_lsx}")

    done = set(
        query_df(
            """
            SELECT ma_tram
            FROM nhat_ky_cong_doan
            WHERE ma_lsx = ?
              AND thoi_diem_ket_thuc IS NOT NULL
            """,
            (ma_lsx,),
        )["ma_tram"]
    )

    for station in stations_in_order(lsx["ma_san_pham"]):
        if station not in done:
            return station

    return None


def input_quantity(ma_lsx, ma_tram):
    """Số lượng đầu vào của một trạm."""
    lsx = fetch_one(
        """
        SELECT ma_san_pham, so_luong_ke_hoach
        FROM lenh_san_xuat
        WHERE ma_lsx = ?
        """,
        (ma_lsx,),
    )

    if lsx is None:
        raise ValueError(f"Không tìm thấy lệnh {ma_lsx}")

    route = stations_in_order(lsx["ma_san_pham"])

    if ma_tram not in route:
        raise ValueError(f"Trạm {ma_tram} không thuộc quy trình")

    index = route.index(ma_tram)

    if index == 0:
        return int(lsx["so_luong_ke_hoach"])

    previous = fetch_one(
        """
        SELECT so_luong_dat
        FROM nhat_ky_cong_doan
        WHERE ma_lsx = ?
          AND ma_tram = ?
          AND thoi_diem_ket_thuc IS NOT NULL
        ORDER BY id DESC
        LIMIT 1
        """,
        (ma_lsx, route[index - 1]),
    )

    return int(previous["so_luong_dat"]) if previous else 0


def issue_material(ma_lsx, ts, conn):
    """Xuất vật tư theo BOM và FIFO. Trả về lô vật tư chính."""
    order = conn.execute(
        """
        SELECT ma_san_pham, so_luong_ke_hoach
        FROM lenh_san_xuat
        WHERE ma_lsx = ?
        """,
        (ma_lsx,),
    ).fetchone()

    if order is None:
        raise ValueError(f"Không tìm thấy lệnh {ma_lsx}")

    bom = conn.execute(
        """
        SELECT ma_vat_tu, dinh_muc, ty_le_hao_hut_pct
        FROM bom
        WHERE ma_san_pham = ?
        ORDER BY ma_vat_tu
        """,
        (order["ma_san_pham"],),
    ).fetchall()

    if not bom:
        raise ValueError("Sản phẩm chưa có định mức BOM")

    primary_lot = None

    # Kiểm tra tồn kho trước khi xuất.
    requirements = []

    for item in bom:
        quantity = (
            float(item["dinh_muc"])
            * int(order["so_luong_ke_hoach"])
            * (1 + float(item["ty_le_hao_hut_pct"] or 0) / 100)
        )

        lots = conn.execute(
            """
            SELECT ma_lo, so_luong_con
            FROM lo_vat_tu
            WHERE ma_vat_tu = ?
              AND so_luong_con > 0
            ORDER BY ngay_nhap, ma_lo
            """,
            (item["ma_vat_tu"],),
        ).fetchall()

        available = sum(float(lot["so_luong_con"]) for lot in lots)

        if available + 1e-9 < quantity:
            raise ValueError(
                f"Không đủ vật tư {item['ma_vat_tu']}: "
                f"cần {quantity}, còn {available}"
            )

        requirements.append((item["ma_vat_tu"], quantity, lots))

    # Xuất từng vật tư theo thứ tự lô nhập trước.
    for ma_vat_tu, required, lots in requirements:
        remaining = required

        for lot in lots:
            if remaining <= 1e-9:
                break

            available = float(lot["so_luong_con"])
            issued = min(available, remaining)

            conn.execute(
                """
                UPDATE lo_vat_tu
                SET so_luong_con = so_luong_con - ?
                WHERE ma_lo = ?
                """,
                (issued, lot["ma_lo"]),
            )

            conn.execute(
                """
                INSERT INTO giao_dich_kho
                    (ma_lo, loai, so_luong, ma_lsx, thoi_diem)
                VALUES (?, 'xuất', ?, ?, ?)
                """,
                (lot["ma_lo"], issued, ma_lsx, ts),
            )

            if primary_lot is None:
                primary_lot = lot["ma_lo"]

            remaining -= issued

    return primary_lot


def start_operation(ma_lsx, ma_tram, ts=None, ma_nv=None):
    """Bắt đầu công đoạn sau khi kiểm tra trạng thái và thứ tự trạm."""
    ts = ts or now_str()

    with transaction() as conn:
        order = conn.execute(
            """
            SELECT ma_san_pham, trang_thai
            FROM lenh_san_xuat
            WHERE ma_lsx = ?
            """,
            (ma_lsx,),
        ).fetchone()

        if order is None:
            raise ValueError(f"Không tìm thấy lệnh {ma_lsx}")

        if order["trang_thai"] not in (P.DA_PHAT_LENH, P.DANG_SX):
            raise ValueError("Lệnh chưa được phát hoặc không ở trạng thái sản xuất")

        route = stations_in_order(order["ma_san_pham"])

        if ma_tram not in route:
            raise ValueError(f"Trạm {ma_tram} không thuộc quy trình")

        done = {
            row["ma_tram"]
            for row in conn.execute(
                """
                SELECT ma_tram
                FROM nhat_ky_cong_doan
                WHERE ma_lsx = ?
                  AND thoi_diem_ket_thuc IS NOT NULL
                """,
                (ma_lsx,),
            ).fetchall()
        }

        expected = next(
            (station for station in route if station not in done),
            None,
        )

        if ma_tram != expected:
            raise ValueError(
                f"Sai thứ tự công đoạn. Trạm tiếp theo phải là {expected}"
            )

        active = conn.execute(
            """
            SELECT id
            FROM nhat_ky_cong_doan
            WHERE ma_lsx = ?
              AND ma_tram = ?
              AND thoi_diem_ket_thuc IS NULL
            """,
            (ma_lsx, ma_tram),
        ).fetchone()

        if active:
            raise ValueError("Công đoạn này đang được thực hiện")

        if ma_nv is None:
            assignment = conn.execute(
                """
                SELECT ma_nv
                FROM phan_cong
                WHERE ma_lsx = ? AND ma_tram = ?
                """,
                (ma_lsx, ma_tram),
            ).fetchone()

            if assignment:
                ma_nv = assignment["ma_nv"]

        lot = None

        # Chỉ xuất vật tư khi bắt đầu trạm đầu tiên.
        if route and ma_tram == route[0]:
            existing_issue = conn.execute(
                """
                SELECT id
                FROM giao_dich_kho
                WHERE ma_lsx = ? AND loai = 'xuất'
                LIMIT 1
                """,
                (ma_lsx,),
            ).fetchone()

            if existing_issue is None:
                lot = issue_material(ma_lsx, ts, conn)
            else:
                lot_row = conn.execute(
                    """
                    SELECT ma_lo
                    FROM giao_dich_kho
                    WHERE ma_lsx = ? AND loai = 'xuất'
                    ORDER BY id
                    LIMIT 1
                    """,
                    (ma_lsx,),
                ).fetchone()
                lot = lot_row["ma_lo"] if lot_row else None

        if order["trang_thai"] == P.DA_PHAT_LENH:
            P.change_status(ma_lsx, P.DANG_SX, ts, conn)

        cursor = conn.execute(
            """
            INSERT INTO nhat_ky_cong_doan (
                ma_lsx,
                ma_tram,
                ma_nv,
                ma_lo_vat_tu,
                thoi_diem_bat_dau
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (ma_lsx, ma_tram, ma_nv, lot, ts),
        )

        return cursor.lastrowid



def finish_operation(log_id, so_dat, so_loi, ts=None):
    """Kết thúc công đoạn và cập nhật kết quả nếu là trạm cuối."""
    ts = ts or now_str()

    if so_dat < 0 or so_loi < 0:
        raise ValueError("Số lượng đạt và lỗi không được âm")

    with transaction() as conn:
        log = conn.execute(
            """
            SELECT id, ma_lsx, ma_tram, thoi_diem_ket_thuc
            FROM nhat_ky_cong_doan
            WHERE id = ?
            """,
            (log_id,),
        ).fetchone()

        if log is None:
            raise ValueError("Không tìm thấy nhật ký công đoạn")

        if log["thoi_diem_ket_thuc"] is not None:
            raise ValueError("Công đoạn đã kết thúc")

        ma_lsx = log["ma_lsx"]
        ma_tram = log["ma_tram"]

        incoming = input_quantity(ma_lsx, ma_tram)

        if so_dat + so_loi > incoming:
            raise ValueError(
                f"Tổng số đạt và lỗi ({so_dat + so_loi}) "
                f"vượt số lượng đầu vào ({incoming})"
            )

        conn.execute(
            """
            UPDATE nhat_ky_cong_doan
            SET thoi_diem_ket_thuc = ?,
                so_luong_dat = ?,
                so_luong_loi = ?
            WHERE id = ?
            """,
            (ts, so_dat, so_loi, log_id),
        )

        order = conn.execute(
            """
            SELECT ma_san_pham
            FROM lenh_san_xuat
            WHERE ma_lsx = ?
            """,
            (ma_lsx,),
        ).fetchone()

        route = stations_in_order(order["ma_san_pham"])

        if route and ma_tram == route[-1]:
            total_defects = conn.execute(
                """
                SELECT COALESCE(SUM(so_luong_loi), 0)
                FROM nhat_ky_cong_doan
                WHERE ma_lsx = ?
                  AND thoi_diem_ket_thuc IS NOT NULL
                """,
                (ma_lsx,),
            ).fetchone()[0]

            conn.execute(
                """
                UPDATE lenh_san_xuat
                SET so_luong_dat = ?,
                    so_luong_loi = ?
                WHERE ma_lsx = ?
                """,
                (so_dat, total_defects, ma_lsx),
            )

            P.change_status(ma_lsx, P.HOAN_THANH, ts, conn)

        return True



def wip_status():
    """Bảng WIP gồm lệnh đang sản xuất, trạm hiện tại và số trạm đã qua."""
    return query_df(
        """
        SELECT
            l.ma_lsx,
            l.ma_dh,
            l.ma_san_pham,
            l.so_luong_ke_hoach,
            l.so_luong_dat,
            l.so_luong_loi,
            l.trang_thai,
            (
                SELECT n.ma_tram
                FROM nhat_ky_cong_doan n
                WHERE n.ma_lsx = l.ma_lsx
                  AND n.thoi_diem_ket_thuc IS NULL
                ORDER BY n.id DESC
                LIMIT 1
            ) AS tram_hien_tai,
            (
                SELECT COUNT(*)
                FROM nhat_ky_cong_doan n
                WHERE n.ma_lsx = l.ma_lsx
                  AND n.thoi_diem_ket_thuc IS NOT NULL
            ) AS so_tram_da_qua
        FROM lenh_san_xuat l
        WHERE l.trang_thai IN (?, ?)
        ORDER BY l.ma_lsx
        """,
        (P.DA_PHAT_LENH, P.DANG_SX),
    )


def trace_order(ma_lsx):
    """Truy xuất lịch sử công đoạn và giao dịch vật tư của một lệnh."""
    order = query_df(
        """
        SELECT
            l.*,
            d.ma_kh,
            d.ngay_dat,
            d.ngay_giao
        FROM lenh_san_xuat l
        JOIN don_hang d ON d.ma_dh = l.ma_dh
        WHERE l.ma_lsx = ?
        """,
        (ma_lsx,),
    )

    if order.empty:
        raise ValueError(f"Không tìm thấy lệnh {ma_lsx}")

    operations = query_df(
        """
        SELECT
            n.*,
            t.ten_tram
        FROM nhat_ky_cong_doan n
        LEFT JOIN tram t ON t.ma_tram = n.ma_tram
        WHERE n.ma_lsx = ?
        ORDER BY n.id
        """,
        (ma_lsx,),
    )

    materials = query_df(
        """
        SELECT
            g.id,
            g.ma_lo,
            lv.ma_vat_tu,
            v.ten_vat_tu,
            g.loai,
            g.so_luong,
            g.thoi_diem
        FROM giao_dich_kho g
        JOIN lo_vat_tu lv ON lv.ma_lo = g.ma_lo
        JOIN vat_tu v ON v.ma_vat_tu = lv.ma_vat_tu
        WHERE g.ma_lsx = ?
        ORDER BY g.id
        """,
        (ma_lsx,),
    )

    return {
        "lenh": order,
        "cong_doan": operations,
        "vat_tu": materials,
    }


def trace_lot(ma_lo):
    """Truy xuất ngược lô vật tư đến lệnh, đơn hàng và khách hàng."""
    return query_df(
        """
        SELECT
            g.ma_lo,
            lv.ma_vat_tu,
            v.ten_vat_tu,
            g.ma_lsx,
            l.ma_dh,
            d.ma_kh,
            kh.ten_kh,
            g.so_luong,
            g.thoi_diem
        FROM giao_dich_kho g
        JOIN lo_vat_tu lv ON lv.ma_lo = g.ma_lo
        JOIN vat_tu v ON v.ma_vat_tu = lv.ma_vat_tu
        JOIN lenh_san_xuat l ON l.ma_lsx = g.ma_lsx
        JOIN don_hang d ON d.ma_dh = l.ma_dh
        LEFT JOIN khach_hang kh ON kh.ma_kh = d.ma_kh
        WHERE g.ma_lo = ?
          AND g.loai = 'xuất'
        ORDER BY g.thoi_diem, g.ma_lsx
        """,
        (ma_lo,),
    )
