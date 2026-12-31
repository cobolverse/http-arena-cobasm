       IDENTIFICATION DIVISION.
       PROGRAM-ID. TEST-OPT.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
       01 N BINARY-LONG.
       01 V BINARY-LONG.
       01 I BINARY-LONG.
       01 J BINARY-LONG.
       01 K BINARY-LONG.
       PROCEDURE DIVISION.
       MAIN-PARA.
           PERFORM VARYING N FROM -5 BY 1 UNTIL N > 8
               EVALUATE N
                   WHEN -2 WHEN 0 MOVE 7 TO V
                   WHEN 1 MOVE 10 TO V
                   WHEN 2 MOVE 20 TO V
                   WHEN 4 MOVE 40 TO V
                   WHEN OTHER MOVE 99 TO V
               END-EVALUATE
               DISPLAY V
           END-PERFORM
           MOVE 4 TO N
           EVALUATE N
               WHEN 1 MOVE 1 TO V
               WHEN 2 MOVE 2 TO V
               WHEN 3 MOVE 3 TO V
               WHEN 4 MOVE 4 TO V
               WHEN 4 MOVE 900 TO V
               WHEN OTHER MOVE 99 TO V
           END-EVALUATE
           DISPLAY V
           MOVE 77 TO V
           MOVE 9 TO N
           EVALUATE N
               WHEN 1 MOVE 1 TO V
               WHEN 2 MOVE 2 TO V
               WHEN 3 MOVE 3 TO V
               WHEN 4 MOVE 4 TO V
           END-EVALUATE
           DISPLAY V
           MOVE 0 TO V
           PERFORM VARYING I FROM 1 BY 1 UNTIL I > 8
               PERFORM LEAF-INCR
               PERFORM LEAF-LOOP
               PERFORM EARLY-RETURN
           END-PERFORM
           DISPLAY V
           MOVE 0 TO V
           PERFORM VARYING I FROM 1 BY 1 UNTIL I > 8
               PERFORM ONE-CALL
               ADD 100 TO V
           END-PERFORM
           DISPLAY V
           PERFORM TWICE-CALL
           PERFORM TWICE-CALL
           DISPLAY V
           STOP RUN.
       LEAF-INCR.
           ADD I TO V.
       LEAF-LOOP.
           PERFORM VARYING J FROM 1 BY 1 UNTIL J > 4
               IF J = 3
                   EXIT PERFORM
               END-IF
               ADD J TO V
           END-PERFORM.
       EARLY-RETURN.
           IF I > 4
               EXIT PARAGRAPH
           END-IF
           ADD 100 TO V.
       ONE-CALL.
           PERFORM VARYING J FROM 1 BY 1 UNTIL J > 5
               IF J > I
                   EXIT PARAGRAPH
               END-IF
               PERFORM INNER-CALL
               ADD 1 TO V
           END-PERFORM.
       INNER-CALL.
           PERFORM VARYING K FROM 1 BY 1 UNTIL K > 5
               IF K = 3
                   EXIT PERFORM
               END-IF
               ADD 10 TO V
           END-PERFORM.
       TWICE-CALL.
           ADD 7 TO V.
