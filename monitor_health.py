"""Technical monitoring status, separate from suspicion and review scores."""
from dataclasses import dataclass
from models import RiskEvent

VIDEO_MESSAGES = {
    'CAMERA_READ_FAILED': ('카메라 영상을 받을 수 없습니다', '시험과 입력 감시는 계속됩니다. 카메라 연결을 확인해 주세요.',
                           'Camera unavailable', 'The exam and input monitoring continue. Check the camera.'),
    'FACE_TOO_SMALL': ('얼굴이 작아 영상 판단이 제한됩니다', '카메라에 얼굴이 더 크게 보이도록 위치를 조정해 주세요.',
                       'Face too small for reliable analysis', 'Move closer to the camera.'),
    'POSE_UNAVAILABLE': ('머리·시선 방향을 판단할 수 없습니다', '카메라 위치와 조명을 확인하고 정면을 바라봐 주세요.',
                         'Head and gaze analysis unavailable', 'Check camera position and lighting; face forward.'),
}
REVIEW_FAILURE = ('감독관 확인창 실행 실패 · 재시도 중', '확인 대기는 유지됩니다. 5초 간격으로 다시 시도합니다.',
                  'Review window launch failed', 'Review remains pending. Retrying every 5 seconds.')


@dataclass
class MonitoringHealth:
    video_status: str = ''
    review_failed: bool = False
    candidate: str = ''
    candidate_since: float = 0.0

    def update(self, vision, now, *, camera_failed=False, review_failed=False):
        candidate = vision.head_status if vision.calibration_ready else ''
        if candidate not in {'FACE_TOO_SMALL', 'POSE_UNAVAILABLE'}:
            candidate = ''
        if candidate != self.candidate:
            self.candidate, self.candidate_since = candidate, now
        status = ('CAMERA_READ_FAILED' if camera_failed else
                  candidate if candidate and now - self.candidate_since >= 2.0 else '')
        self.review_failed = review_failed
        if status == self.video_status:
            return []
        self.video_status = status
        detail = VIDEO_MESSAGES[status][0] if status else '영상 수신·판단 제한 안내 해제'
        return [RiskEvent(now, 'system', 'VIDEO_STATUS', 0, value=status or 'AVAILABLE',
                          context=detail + '; 기술 상태 안내, 부정행위 점수 아님')]

    @property
    def messages(self):
        return ([VIDEO_MESSAGES[self.video_status]] if self.video_status else []) + ([REVIEW_FAILURE] if self.review_failed else [])
