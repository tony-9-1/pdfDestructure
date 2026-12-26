import unittest
from scan import *
import pymupdf as pdf


class Orientation(unittest.TestCase):
    def test_angles(self):
        with pdf.open() as doc:
            p=doc.new_page()
            for i in range(18):
                p.insert_text((60,60+35*i),"Payment is due within thirty days of receiving your statement.",fontsize=14)
            gray,scale=raster(p)
            for turns in range(4):
                img=np.rot90(gray,turns)
                corrected,m,meta=orient(img)
                self.assertTrue(np.array_equal(corrected,gray),meta)
                pts=np.array([[[22.,55.],[200.,170.]]])
                restored=cv2.transform(cv2.transform(pts,m),cv2.invertAffineTransform(m))
                self.assertTrue(np.allclose(pts,restored))
            self.assertEqual(prepare(np.full((600,800),255,np.uint8))[2]["counterclockwise"],0)


class Deskew(unittest.TestCase):
    def test_skew(self):
        base=np.full((850,1100),220,np.uint8)
        for y in range(80,800,52):
            cv2.putText(base,"A late payment fee of $35 applies.",(120,y),0,1.25,110,2)
        for a in (-6,-2.4,0,1.3,5):
            img=cv2.warpAffine(base,cv2.getRotationMatrix2D((550,425),a,1),(1100,850),borderValue=220)
            result,m,meta=clean(img,np.eye(2,3),{})
            self.assertAlmostEqual(meta["deskewDegrees"],-a,delta=.25)
            self.assertLessEqual(abs(deskew_angle(result)),.25)
            self.assertTrue(meta["contrastAdjusted"])
            pts=cv2.transform(np.float64([[[0,0],[1100,850]]]),m)
            self.assertTrue((pts>=-1).all() and (pts<=[result.shape[1]+1,result.shape[0]+1]).all())


class English(unittest.TestCase):
    def test_phrases(self):
        img=np.full((720,1450),255,np.uint8)
        phrases=["Late payment fee is $35.00", "The rate is 12.50% per year", "No fee applies after 30 days"]
        for i,x in enumerate(phrases):
            cv2.putText(img,x,(75,120+i*150),0,1.6,0,3,cv2.LINE_AA)
        text=' '.join(x[1] for x in text_rows(english(img)))
        for phrase in phrases:
            self.assertIn(phrase,text)
        self.assertFalse(english(np.full_like(img,255)))


def grid():
    img=np.full((850,1400),255,np.uint8)
    for x in (80,750,1300):
        cv2.line(img,(x,200),(x,650),0,3)
    for y in (200,350,500,650):
        cv2.line(img,(80,y),(1300,y),0,3)
    for i,row in enumerate([("Fee","Amount"),("Late payment","$35"),("Annual fee","$100")]):
        for j,value in enumerate(row):
            cv2.putText(img,value,(120+j*680,295+i*150),0,1.5,0,3,cv2.LINE_AA)
    cv2.putText(img,"Terms apply",(100,100),0,1.3,0,3)
    return img


class Tables(unittest.TestCase):
    def test_grid(self):
        image=grid()
        result,rest=tables(image,english(image))
        self.assertTrue(result)
        self.assertEqual(result[0][1],[["Fee","Amount"],["Late payment","$35"],["Annual fee","$100"]])
        self.assertEqual(" ".join(w[5] for w in rest),"Terms apply")

    def test_no_grid(self):
        img=np.full_like(grid(),255)
        for x in range(3):
            cv2.rectangle(img,(40,50+140*x),(1180,145+140*x),0,3)
        self.assertFalse(list(grid_candidates(img)))


class TableIntegration(unittest.TestCase):
    def test_pdf(self):
        from server import extract_page
        with pdf.open() as doc:
            p=doc.new_page(width=700,height=425)
            img=grid()
            img=cv2.warpAffine(img,cv2.getRotationMatrix2D((700,425),2,1),(1400,850),borderValue=255)
            p.insert_image(p.rect,stream=cv2.imencode(".png",img)[1].tobytes())
            r=extract_page(doc,0,False)
            self.assertEqual(r["status"],"success",r)
            self.assertEqual([x["rows"] for x in r["blocks"] if x["type"]=="table"],
                             [[["Fee","Amount"],["Late payment","$35"],["Annual fee","$100"]]],r)


class Quality(unittest.TestCase):
    def test_triage(self):
        from server import assess_quality,review_indices
        page=dict(status="success",extraction="ocr",warnings=[],scan={"orientationConfidence":4},
                  blocks=[dict(type="text",text="This is a clear introductory page with no figures.",confidence=.99)])
        page["visualReviewBlocks"]=review_indices(page)
        good=assess_quality(page)
        self.assertFalse(good["requiresReview"])
        for name,val in (("uncoveredInk",.8),("weakNumericWords",2)):
            page["scan"][name]=val
            result=assess_quality(page)
            self.assertTrue(result["requiresReview"])
            self.assertLess(result["score"],good["score"])
            del page["scan"][name]
        page["blocks"][0]["text"]="The fee for a late payment is $35."
        page["visualReviewBlocks"]=review_indices(page)
        self.assertTrue(assess_quality(page)["requiresReview"])
        self.assertEqual(assess_quality(dict(status="failed"))["score"],0)
        page["blocks"][0]["text"]="YoumayapplyforaRefundbycompletingthisRefundApplication"
        self.assertIn("possible_joined_words",assess_quality(page)["deductions"])
