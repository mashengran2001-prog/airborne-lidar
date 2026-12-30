"""D-LiDAR2000 离线 GNSS/INS 联合平滑。平滑位置、速度、姿态及零偏，并估计架次内的 IMU 比例因子。"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from pyproj import Transformer
from scipy.linalg import solveh_banded
from scipy.spatial.transform import Rotation

# 飞马 LiDAR2000，天线相位中心相对 IMU 的偏移量（前、右、下），单位 m。
ANTENNA = np.array([0.007, 0.193, -0.140])
EARTH_RATE = 7.2921151467e-5
A = 6378137.0
ECC2 = 6.6943799901413165e-3
TO_XYZ = Transformer.from_crs(4979, 4978, always_xy=True)
TO_LLH = Transformer.from_crs(4978, 4979, always_xy=True)
I3 = np.eye(3)
POS, VEL, ANGLE, ACC_BIAS, GYRO_BIAS = [slice(i, i+3) for i in range(0, 15, 3)]


def cross_matrix(x):
    a = np.zeros((len(x), 3, 3))
    a[:, 0, 1], a[:, 0, 2], a[:, 1, 2] = -x[:, 2], x[:, 1], -x[:, 0]
    return a - a.transpose(0, 2, 1)


def mv(matrix, vector):
    return np.einsum("...ij,...j->...i", matrix, vector)


def trans(matrix):
    return matrix.swapaxes(-1, -2)


def exp(rotvec):
    return Rotation.from_rotvec(rotvec).as_matrix()


def log(matrix):
    return Rotation.from_matrix(matrix).as_rotvec()


def prefix_rotation(matrices):
    """Ordered inclusive product of a time series of 3-D rotations."""
    n = len(matrices)
    if n < 2:
        return matrices
    output = np.empty_like(matrices)
    output[0] = matrices[0]
    odd = prefix_rotation(matrices[:-1:2] @ matrices[1::2])
    output[1::2] = odd
    output[2::2] = odd[:(n-1)//2] @ matrices[2::2]
    return output


def ecef_to_ned(lat, lon):
    """Geodetic radians. Rows point north, east and down."""
    sl, cl, so, co = np.sin(lat), np.cos(lat), np.sin(lon), np.cos(lon)
    return np.stack([
        np.stack([-sl*co, -sl*so, cl], -1),
        np.stack([-so, co, np.zeros_like(so)], -1),
        np.stack([-cl*co, -cl*so, -sl], -1),
    ], -2)


class LocalFrame:
    def __init__(self, llh):
        lat, lon, self.height = np.median(llh, axis=0)
        self.origin = np.array(TO_XYZ.transform(lon, lat, self.height))
        self.basis = ecef_to_ned(np.deg2rad(lat), np.deg2rad(lon))
        self.omega = self.basis[:, 2] * EARTH_RATE
        s2 = np.sin(np.deg2rad(lat))**2
        denom = np.sqrt(1 - ECC2*s2)
        self.radii = np.array([A*(1-ECC2)/denom**3, A/denom])
        self.g0 = 9.7803253359*(1 + 0.00193185265241*s2)/denom - 3.086e-6*self.height

    def to_local(self, llh):
        lat, lon, h = llh.T
        xyz = np.column_stack(TO_XYZ.transform(lon, lat, h))
        return (xyz - self.origin) @ self.basis.T

    def gravity(self, p):
        g = np.empty_like(p)
        g[:, :2] = -self.g0 * p[:, :2] / self.radii
        g[:, 2] = self.g0 + 3.086e-6*p[:, 2]
        return g

    def to_geodetic(self, p):
        xyz = p @ self.basis + self.origin
        lon, lat, h = TO_LLH.transform(*xyz.T)
        return np.column_stack([np.deg2rad(lat), np.deg2rad(lon), h])


@dataclass
class State:
    position: np.ndarray
    velocity: np.ndarray
    body: np.ndarray
    accel_bias: np.ndarray
    gyro_bias: np.ndarray

    def update(self, dx):
        self.position += dx[:, POS]
        self.velocity += dx[:, VEL]
        self.body = exp(dx[:, ANGLE]) @ self.body
        self.accel_bias += dx[:, ACC_BIAS]
        self.gyro_bias += dx[:, GYRO_BIAS]


class Intervals:
    """Navigation nodes use the nearest IMR stamp, with sub-sample antenna timing retained."""
    def __init__(self, imu, gps_time, frame):
        right = np.searchsorted(imu.time, gps_time).clip(1, len(imu.time)-1)
        k = right - (gps_time - imu.time[right-1] < imu.time[right] - gps_time)
        if np.any(np.diff(k) <= 0):
            raise ValueError("GNSS 时间重复或快于 IMU，无法对齐")
        subset = slice(k[0], k[-1]+1)
        self.frame = frame
        self.t = imu.time[subset]
        self.raw_dv = imu.dv[subset]
        self.raw_da = imu.dtheta[subset]
        self.rate = imu.rate
        self.k = k - k[0]
        self.tk = self.t[self.k]
        self.dt = np.diff(self.t)
        self.h = np.diff(self.tk)
        self.node = np.repeat(np.arange(len(k)-1), np.diff(k))
        self.t0 = self.tk[self.node]
        self.elapsed = self.t[1:] - self.t0
        self.remain = self.h[self.node] - self.elapsed + self.dt/2
        self.spin = exp(-self.elapsed[:, None]*frame.omega)
        self.earth_step = self.spin[self.k[1:]-1]
        self.lag = (gps_time - self.tk)[:, None]
        self.update_scale(np.zeros(6))

    def update_scale(self, scale):
        self.scale = scale
        self.da = self.raw_da * (1 + scale[:3])
        self.dv = self.raw_dv * (1 + scale[3:])
        self.lever = exp(self.da[self.k] * self.rate * self.lag) @ ANTENNA

    def increments(self, state):
        # IMR increments end at their timestamp. Apply two-sample coning/sculling terms.
        angle = self.da[1:] - state.gyro_bias[self.node]*self.dt[:, None]
        force = self.dv[1:] - state.accel_bias[self.node]*self.dt[:, None]
        prior_angle = np.vstack([angle[0], angle[:-1]])
        prior_force = np.vstack([force[0], force[:-1]])
        corrected = angle + np.cross(prior_angle, angle)/12
        scull = np.cross(prior_angle, force) + np.cross(prior_force, angle)
        body_dv = force + np.cross(angle, force)*0.5 + scull/12
        cumulative = np.concatenate([I3[None], prefix_rotation(exp(corrected))])
        start = state.body[:-1] @ trans(cumulative[self.k[:-1]])
        rotations = start[self.node] @ cumulative[:-1]
        rotations[1:] = self.spin[:-1] @ rotations[1:]
        rotations[self.k[:-1]] = state.body[:-1]
        specific = mv(rotations, body_dv)
        acceleration = self.frame.gravity(state.position[:-1]) - 2*np.cross(self.frame.omega, state.velocity[:-1])
        delta = specific + acceleration[self.node]*self.dt[:, None]
        predicted = self.earth_step @ start @ cumulative[self.k[1:]]
        return delta, specific, predicted, rotations

    def initial_state(self, observations):
        # Estimate initial gyro bias from a stationary start, if recorded.
        n = len(self.tk)
        gyro = np.zeros(3)
        j = np.searchsorted(self.tk, self.tk[0]+6)
        if j < n and j > 3 and np.max(np.ptp(observations[:j], axis=0)) < 0.25:
            first, last = self.k[1], self.k[j-1]
            gyro = self.da[first+1:last+1].sum(0)/(self.t[last]-self.t[first])
        q = prefix_rotation(exp(self.da[1:] - self.dt[:, None]*gyro))
        q = np.concatenate([I3[None], q])
        # Initial alignment by matching integrated accelerometer increments to GNSS
        # velocity changes. Heading is observed during manoeuvres, not set to course.
        epochs = np.searchsorted(self.tk, np.arange(self.tk[0], self.tk[-1], 0.6))
        if len(epochs) < 6:
            raise ValueError("可用惯导时段过短")
        dt = np.diff(self.tk[epochs])
        speed = np.diff(observations[epochs], axis=0)/dt[:, None]
        expected = np.diff(speed, axis=0) - self.frame.gravity(observations[epochs[1:-1]]) * (
            (dt[1:]+dt[:-1])/2)[:, None]
        inertial = np.vstack([np.zeros(3), np.cumsum(mv(q[:-1], self.dv[1:]), axis=0)])
        mid = np.searchsorted(self.t, (self.tk[epochs[:-1]] + self.tk[epochs[1:]])/2)
        integrated = np.diff(inertial[mid], axis=0)
        reference = exp((self.tk[epochs[1:-1]]-self.tk[0])[:, None] * self.frame.omega)
        alignment = Rotation.align_vectors(mv(reference, expected), integrated)[0].as_matrix()
        body = exp(-(self.tk-self.tk[0])[:, None]*self.frame.omega) @ alignment @ q[self.k]
        position = observations - mv(body, self.lever)
        velocity = np.gradient(position, self.tk, axis=0)
        return State(position - velocity*self.lag, velocity, body, np.zeros((n, 3)), np.tile(gyro, (n, 1)))

    def dense_solution(self, state):
        # Integrate between smoothed nodes. End-point closure uses a cubic Hermite correction.
        delta, _, predicted, rotations = self.increments(state)
        rot_error = log(state.body[1:] @ trans(predicted))
        t = self.t[:-1] - self.t0
        h = self.h[self.node]
        u = (t/h)[:, None]
        body = exp(rot_error[self.node]*u) @ rotations
        body = np.concatenate([body, state.body[-1:]])
        dv = np.vstack([np.zeros(3), np.cumsum(delta, axis=0)])
        v = state.velocity[:-1][self.node] + dv[:-1] - dv[self.k[:-1]][self.node]
        dp = np.vstack([np.zeros(3), np.cumsum((v+delta/2)*self.dt[:, None], axis=0)])
        p = state.position[:-1][self.node] + dp[:-1] - dp[self.k[:-1]][self.node]
        rp = (np.diff(state.position, axis=0) - np.diff(dp[self.k], axis=0))[self.node]
        rv = (np.diff(state.velocity, axis=0) - np.diff(dv[self.k], axis=0))[self.node]
        p += u*u*((3-2*u)*rp+(u-1)*h[:, None]*rv)
        v += 6*u*(1-u)*rp/h[:, None] + (3*u*u-2*u)*rv
        p = np.vstack([p, state.position[-1]])
        v = np.vstack([v, state.velocity[-1]])
        llh = self.frame.to_geodetic(p)
        local = ecef_to_ned(llh[:, 0], llh[:, 1]) @ self.frame.basis.T
        attitude = Rotation.from_matrix(local @ body).as_euler("xyz")
        velocity = mv(local, v)
        acc = np.gradient(velocity, self.t, axis=0)
        rate = self.da/np.gradient(self.t)[:, None] - state.gyro_bias[np.r_[self.node, -1]]
        return np.column_stack([self.t, llh, velocity, attitude, np.zeros(len(p)), acc, rate])


def _normal_equations(intervals, state):
    h = intervals.h
    dt = h[:, None]
    delta, specific, predicted, rotations = intervals.increments(state)
    starts = intervals.k[:-1]
    summed = lambda x: np.add.reduceat(x, starts, axis=0)
    dv = summed(delta)
    dp = summed(delta * intervals.remain[:, None])
    r = np.column_stack([
        state.velocity[:-1] * dt + dp - np.diff(state.position, axis=0),
        dv - np.diff(state.velocity, axis=0),
        log(predicted @ trans(state.body[1:])),
        -np.diff(state.accel_bias, axis=0),
        -np.diff(state.gyro_bias, axis=0),
    ])
    step = dt[:, :, None]
    F = np.tile(np.eye(15), (len(h), 1, 1))
    F[:, POS, VEL] = step * I3
    F[:, POS, ANGLE] = -cross_matrix(summed(specific * intervals.remain[:, None]))
    F[:, VEL, ANGLE] = -cross_matrix(summed(specific))
    F[:, VEL, VEL] -= 2 * step * cross_matrix(intervals.frame.omega[None])
    F[:, ANGLE, ANGLE] = intervals.earth_step
    F[:, ANGLE, GYRO_BIAS] = -state.body[:-1] * step
    F[:, VEL, ACC_BIAS] = -state.body[:-1] * step
    F[:, POS, ACC_BIAS] = F[:, VEL, ACC_BIAS] * step/2
    F[:, VEL, GYRO_BIAS] = F[:, VEL, ANGLE] @ F[:, ANGLE, GYRO_BIAS] / 2
    F[:, POS, GYRO_BIAS] = F[:, VEL, GYRO_BIAS] * step/3

    # Stochastic process weights in SI units, not estimates of survey accuracy.
    accel_rw = 0.004
    angle_rw = np.deg2rad(0.20)/60
    accel_bias_rw = 0.00015
    gyro_bias_rw = np.deg2rad(0.35)/3600
    velocity_variance = accel_rw**2 * h
    variances = np.column_stack([velocity_variance*h*h/12, velocity_variance, angle_rw**2*h,
                                 accel_bias_rw**2*h, gyro_bias_rw**2*h])
    W = np.zeros_like(F)
    axes = np.arange(15)
    W[:, axes, axes] = 1/np.repeat(variances, 3, axis=1)
    W[:, POS, VEL] = W[:, VEL, POS] = -step/2*W[:, POS, POS]
    W[:, VEL, VEL] += (step/2)**2 * W[:, POS, POS]
    W_F = W @ F
    diag = np.zeros((len(h)+1, 15, 15))
    rhs = np.zeros((len(h)+1, 15))
    diag[:-1] = trans(F) @ W_F
    diag[1:] += W
    rhs[:-1] = -mv(trans(W_F), r)
    rhs[1:] += mv(W, r)
    # Six dimensionless corrections shared by all time intervals of this flight.
    # A gyro scale change rotates the later specific-force samples in the same
    # interval. Use the integrated sensitivity at each sample's midpoint.
    G = np.zeros((len(h), 15, 6))
    da = intervals.raw_da[1:]
    dv_raw = intervals.raw_dv[1:]
    dR = rotations * da[:, None, :]
    dR += (rotations @ cross_matrix(intervals.da[1:])) * (da[:, None, :]/2)
    cum = np.concatenate([np.zeros((1, 3, 3)), np.cumsum(dR, axis=0)])
    mid = (cum[:-1] - cum[starts][intervals.node]) + dR/2
    G[:, ANGLE, :3] = summed(dR)
    gyro_dv = -cross_matrix(specific) @ mid
    acc_dv = (rotations @ (I3 + cross_matrix(intervals.da[1:])/2)) * dv_raw[:, None, :]
    G[:, VEL, :3] = summed(gyro_dv)
    G[:, VEL, 3:] = summed(acc_dv)
    G[:, POS, :3] = summed(gyro_dv * intervals.remain[:, None, None])
    G[:, POS, 3:] = summed(acc_dv * intervals.remain[:, None, None])
    WG = W @ G
    coupling = np.zeros((len(h)+1, 15, 6))
    coupling[:-1] = trans(F) @ WG
    coupling[1:] -= WG
    H = np.sum(trans(G) @ WG, axis=0)
    target = -np.sum(mv(trans(WG), r), axis=0)
    return diag, -W_F, rhs, coupling, H, target


def _antenna_factors(system, intervals, state, xyz, sd, carrier):
    diag, lower, rhs = system[:3]
    offset = mv(state.body, intervals.lever)
    antenna = state.position + offset + state.velocity * intervals.lag
    residual = antenna - xyz
    J = np.zeros((len(xyz), 3, 15))
    J[:, :, POS] = I3
    J[:, :, VEL] = intervals.lag[:, :, None] * I3
    J[:, :, ANGLE] = -cross_matrix(offset)
    weighted = J / np.square(sd[:, :, None])
    diag += trans(weighted) @ J
    rhs -= mv(trans(weighted), residual)
    if carrier is not None:
        valid = np.flatnonzero(carrier.enabled)
        err = np.diff(antenna, axis=0)[valid] - carrier.step[valid]
        info = carrier.info[valid]
        last, current = J[valid], J[valid+1]
        left, right = trans(last) @ info, trans(current) @ info
        diag[valid] += left @ last
        diag[valid+1] += right @ current
        lower[valid] -= right @ last
        rhs[valid] += mv(left, err)
        rhs[valid+1] -= mv(right, err)
    return residual


def _solve_banded(diag, lower, rhs, coupling, H, target):
    """Only adjacent 15-state nodes interact, so the normal matrix has 29 subdiagonals."""
    bands = np.zeros((30, rhs.size), order="F")
    for col in range(15):
        bands[:15-col, col::15] = diag[:, col:, col].T
        bands[15-col:30-col, col:-15:15] = lower[:, :, col].T
    # Eliminate the banded time states once for the RHS and all six scale columns.
    B = coupling.reshape(-1, 6)
    right = np.empty((rhs.size, 7), order="F")
    right[:, 0] = rhs.ravel()
    right[:, 1:] = B
    x = solveh_banded(bands, right, lower=True, overwrite_ab=True, overwrite_b=True)
    S = H - B.T @ x[:, 1:]
    S = (S + S.T)*0.5
    ds = np.linalg.solve(S, target - B.T @ x[:, 0])
    correction = (x[:, 0] - x[:, 1:] @ ds).reshape(rhs.shape)
    return correction, ds, np.sqrt(np.diag(np.linalg.inv(S)))


def solve_navigation(imu, fixes, carrier, progress=print):
    frame = LocalFrame(fixes.llh)
    xyz = frame.to_local(fixes.llh)
    intervals = Intervals(imu, fixes.time, frame)
    state = intervals.initial_state(xyz)
    # Gyro/accelerometer drifts are estimated in the same solve as the trajectory.
    for iteration in range(10):
        system = _normal_equations(intervals, state)
        _antenna_factors(system, intervals, state, xyz, fixes.sd, carrier)
        dx, ds, sigma_scale = _solve_banded(*system)
        if not (np.isfinite(ds).all() and np.isfinite(sigma_scale).all()):
            raise RuntimeError("本架次无法独立估计惯导比例因子，请检查惯导增量和固定解时段")
        intervals.update_scale(intervals.scale + ds)
        del system
        state.update(dx)
        correction = np.max(np.linalg.norm(dx[:, POS], axis=1))
        rotation = np.rad2deg(np.max(np.linalg.norm(dx[:, ANGLE], axis=1)))
        progress(f"轨迹平滑第 {iteration+1} 次，位置更新 {correction:.5f} m，姿态更新 {rotation:.5f}°")
        if correction < 0.0001 and rotation < 0.0001 and np.max(np.abs(ds)) < 1e-6:
            break
    if (not np.isfinite(dx).all() or correction > 0.001 or rotation > 0.001 or np.max(np.abs(ds)) > 1e-5):
        raise RuntimeError("GNSS/IMU 平滑未收敛，停止导出。请检查数据授时和飞行架次")
    antenna = state.position + mv(state.body, intervals.lever) + state.velocity*intervals.lag
    residual = antenna - xyz
    track = intervals.dense_solution(state)
    if not np.isfinite(track).all():
        raise RuntimeError("轨迹出现非有限数值")
    info = {
        "iterations": iteration+1,
        "antenna_position_fit_rms_ned_m": np.sqrt(np.mean(residual**2, axis=0)).tolist(),
        "estimated_gyro_bias_deg_s": np.rad2deg(np.median(state.gyro_bias, axis=0)).tolist(),
        "estimated_acc_bias_m_s2": np.median(state.accel_bias, axis=0).tolist(),
        "imu_scale_correction_ppm": (intervals.scale*1e6).tolist(),
        "imu_scale_formal_sd_ppm": (sigma_scale*1e6).tolist(),
        "lever_frd_m": ANTENNA.tolist(),
        "start_s": float(track[0, 0]), "end_s": float(track[-1, 0]),
        "records": len(track), "imu_hz": imu.rate,
        "imu_max_interval_s": float(np.diff(intervals.t).max()),
        "fixes": len(fixes.time), "gnss_max_interval_s": float(np.diff(fixes.time).max()),
        "receiver_sigma_median_neu_m": np.median(fixes.sd, axis=0).tolist()
    }
    if carrier is not None and carrier.enabled.any():
        err = (np.diff(antenna, axis=0) - carrier.step)[carrier.enabled]
        info["phase_step_fit_rms_ned_m"] = np.sqrt((err**2).mean(axis=0)).tolist()
    return track, info
