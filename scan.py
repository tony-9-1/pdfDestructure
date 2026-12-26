"""Local scan processing. Geometric transforms map original pixels to reading order."""
import os
import sys
from pathlib import Path
import cv2
import numpy as np
from PIL import Image
from tesserocr import PyTessBaseAPI, PSM

DATA = os.getenv("PDF_TESSDATA", str(Path(sys.prefix)/"share/tessdata"))
cv2.setNumThreads(2)


def raster(page):
    scale = min(4, 2400 / max(page.rect.width, page.rect.height))
    pix = page.get_pixmap(matrix=__import__('pymupdf').Matrix(scale, scale), colorspace=__import__('pymupdf').csGRAY)
    return np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width), scale


def orientation(gray):
    with PyTessBaseAPI(path=DATA, lang="osd", psm=PSM.OSD_ONLY) as api:
        api.SetVariable("min_characters_to_try", "16")
        api.SetImage(Image.fromarray(gray))
        info = api.DetectOrientationScript() or {}
    angle = info.get("orient_deg", 0)
    score = info.get("orient_conf", 0)
    return angle, round(score, 2)


def orient(gray):
    angle, score = orientation(gray)
    if score < 1.5:
        angle = 0
    h, w = gray.shape
    matrix = np.array([
        [[1,0,0],[0,1,0]],
        [[0,1,0],[-1,0,w]],
        [[-1,0,w],[0,-1,h]],
        [[0,-1,h],[1,0,0]]
    ][angle//90], dtype=float)
    return np.ascontiguousarray(np.rot90(gray,angle//90)), matrix, {
        "counterclockwise": angle, "orientationConfidence": score}


def original_box(points, matrix, scale, page):
    pts = cv2.transform(np.array([points], dtype=float), cv2.invertAffineTransform(matrix))[0] / scale
    import pymupdf as pdf
    rect = pdf.Rect(*pts.min(axis=0), *pts.max(axis=0)) & page.rect
    return rect * page.derotation_matrix


def deskew_angle(gray):
    # Horizontal text lines maximize variance of row ink counts when aligned.
    ratio = min(1, 1100/max(gray.shape))
    small = cv2.resize(gray,None,fx=ratio,fy=ratio,interpolation=cv2.INTER_AREA)
    h,w = small.shape
    mask = cv2.threshold(small,0,1,cv2.THRESH_BINARY_INV+cv2.THRESH_OTSU)[1]
    if mask.sum() < 250 or mask.mean() > .45:
        return 0.
    def score(a):
        m = cv2.getRotationMatrix2D((w/2,h/2),float(a),1)
        projected=cv2.warpAffine(mask,m,(w,h),flags=cv2.INTER_NEAREST).sum(axis=1)
        return float(projected.var())
    best=max(range(-8,9),key=score)
    angle=max([best+i/10 for i in range(-6,7)],key=score)
    return angle if .19 < abs(angle) <= 8 and score(angle)>1.06*score(0) else 0.


def clean(image, matrix, meta):
    lo,hi=np.percentile(image,[1,95])
    if 35 < hi-lo < 215:
        image = np.clip((image.astype(np.float32)-lo)*255/(hi-lo),0,255).astype(np.uint8)
    angle=deskew_angle(image)
    if angle:
        h,w=image.shape
        m=cv2.getRotationMatrix2D((w/2,h/2),angle,1)
        width,height=np.ceil(abs(m[:,:2]) @ [w,h]).astype(int)
        m[:,2] += [(width-w)/2,(height-h)/2]
        image=cv2.warpAffine(image,m,(int(width),int(height)),borderValue=255)
        matrix=m @ np.vstack((matrix,[0,0,1]))
    meta.update(deskewDegrees=round(angle,2),contrastAdjusted=bool(35 < hi-lo < 215))
    return image,matrix,meta

def prepare(gray):
    return clean(*orient(gray))


def english(image):
    """Return words with their line ids, confidence and corrected image coordinates."""
    with PyTessBaseAPI(path=DATA, lang="eng", psm=PSM.AUTO) as api:
        api.SetImage(Image.fromarray(image))
        api.SetSourceResolution(220)
        return parse_words(api.GetTSVText(0))


def parse_words(tsv):
    words=[]
    for row in tsv.splitlines():
        parts=row.split("\t",11)
        if len(parts)!=12 or parts[0]!="5" or not parts[-1].strip():
            continue
        x,y,w,h=map(int,parts[6:10])
        words.append((tuple(parts[2:5]), x,y,x+w,y+h,parts[-1].strip(),float(parts[10])/100))
    return words


def line_groups(words):
    group=[]
    for word in words:
        if group and (word[0]!=group[-1][0] or word[1]-group[-1][3]>3*max(8,word[4]-word[2])):
            yield group
            group=[]
        group.append(word)
    if group:
        yield group


def text_rows(words):
    for group in line_groups(words):
        x,y=min(w[1] for w in group),min(w[2] for w in group)
        right,bottom=max(w[3] for w in group),max(w[4] for w in group)
        yield ([(x,y),(right,y),(right,bottom),(x,bottom)],
               " ".join(w[5] for w in group), sum(w[6] for w in group)/len(group))


def grid_candidates(image):
    """Require continuous horizontal and vertical rules and a complete grid."""
    h,w=image.shape
    ink=cv2.adaptiveThreshold(image,255,cv2.ADAPTIVE_THRESH_MEAN_C,cv2.THRESH_BINARY_INV,31,12)
    def opened(x,y):
        return cv2.morphologyEx(ink,cv2.MORPH_OPEN,np.ones((y,x),np.uint8))
    hor=opened(max(36,w//26),1)
    ver=opened(1,max(30,h//55))
    contours,_=cv2.findContours(hor|ver,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    def peaks(signal,offset):
        indices=np.flatnonzero(signal>.76)
        if not len(indices):
            return []
        return [int(np.mean(g))+offset for g in np.split(indices,np.where(np.diff(indices)>4)[0]+1)]
    for contour in contours:
        x,y,a,b=cv2.boundingRect(contour)
        if a<120 or b<50:
            continue
        xs=peaks((ver[y:y+b,x:x+a]>0).mean(axis=0),x)
        ys=peaks((hor[y:y+b,x:x+a]>0).mean(axis=1),y)
        if not (3<=len(xs)<=25 and 3<=len(ys)<=100):
            continue
        if min(np.diff(xs))<18 or min(np.diff(ys))<14:
            continue
        if max(xs[0]-x,x+a-xs[-1],ys[0]-y,y+b-ys[-1])>10:
            continue
        yield xs,ys


def tables(image,words):
    remaining=list(words)
    results=[]
    for xs,ys in grid_candidates(image):
        rows=[["" for _ in xs[1:]] for _ in ys[1:]]
        members=[]
        for word in remaining:
            _,x,y,r,b,value,conf=word
            i=int(np.searchsorted(ys,(y+b)/2))-1
            j=int(np.searchsorted(xs,(x+r)/2))-1
            if 0<=i<len(rows) and 0<=j<len(rows[i]):
                rows[i][j]=(rows[i][j]+" "+value).strip()
                members.append(word)
        if sum(bool(cell) for row in rows for cell in row)<3:
            continue
        points=[(xs[0],ys[0]),(xs[-1],ys[0]),(xs[-1],ys[-1]),(xs[0],ys[-1])]
        results.append((points,rows,sum(w[6] for w in members)/len(members)))
        consumed=set(members)
        remaining=[w for w in remaining if w not in consumed]
    return results,remaining
